from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from rent_agent.config import load_settings, settings_with_tier
from rent_agent.logging import configure_logging
from rent_agent.models.constraints import DEFAULT_TOP_K, MAX_TOP_K
from rent_agent.pipeline.errors import EmptyResultError, ScrapeError, ValidationError
from rent_agent.pipeline.recommend import recommend as do_recommend
from rent_agent.scraper.multisource import normalize_platforms
from rent_agent.validation import validate_input

app = typer.Typer(
    name="homescout",
    help="HomeScout 租房助手。运行 serve 打开网页版。",
    no_args_is_help=True,
    add_completion=False,
)


def _format_table(rows: list[tuple[int, str, str, str, int, str, str]]) -> str:
    """CLI 表格渲染（产品说明 §8.2 字段一致；格式由开发 Agent 决定）。

    v2.7 新增 SOURCE 列 —— 多平台接入后，用户必须能一眼看出
    「这条是 58 的 / 那条是贝壳的」，否则价格差异无从解释。
    """
    if not rows:
        return "(no recommendations)"
    head = (
        f"{'RANK':<4}  {'SOURCE':<10}  {'DISTRICT':<10}  {'TITLE':<24}  "
        f"{'RENT':>5}  {'AREA·ROOM':<16}  REASON"
    )
    sep = "-" * len(head)
    body = "\n".join(
        f"{r:<4}  {src[:10]:<10}  {d[:10]:<10}  {t[:24]:<24}  {m:>5}  {a[:16]:<16}  {reason}"
        for r, src, d, t, m, a, reason in rows
    )
    return f"{head}\n{sep}\n{body}"


_SOURCE_ICON = {
    "ok": "OK",
    "blocked": "BLOCKED",
    "empty": "EMPTY",
    "failed": "FAILED",
    "unsupported": "N/A",
    "skipped": "SKIP",
}


def _format_sources(sources) -> str:
    """逐数据源状态（v2.7）—— 用户要的「平台拦截反馈」在这里。

    必须把**拦截原因原文**打出来："被哪个平台、用什么方式拦的"
    （antibot 人机验证网关 / 鼠标轨迹验证 / 验证码），
    否则用户只会看到"没房"，无从判断是"真没房"还是"被平台挡了"。
    """
    if not sources:
        return ""
    lines = ["", "----- 数据源状态（逐平台） -----"]
    for s in sources:
        head = (
            f"[{_SOURCE_ICON.get(s.status, s.status):>7}] {s.label} ({s.platform})"
        )
        tail = f" · 抓到 {s.listings} 条 / 命中该区 {s.matched} 条 · {s.duration_ms}ms"
        lines.append(head + tail)
        if s.detail:
            lines.append(f"          ↳ {s.detail}")
        if s.status == "blocked":
            lines.append("          ↳ 该源本次未贡献任何房源；已自动使用其它源的结果")
        # v2.9：该源在本区的真实房源池大小（“给不满”时用来区分两种原因）
        if getattr(s, "district_unique", 0):
            tail_note = (
                "（已翻至本轮上限）" if getattr(s, "pool_exhausted", False) else "（仍在收集中）"
            )
            lines.append(f"          ↳ 该区房源池：{s.district_unique} 套{tail_note}")
        if s.robots:
            lines.append(f"          ↳ robots: {s.robots}")
    return "\n".join(lines)


def _format_summary(scrape, top_k: int | None = None) -> str:
    body = (
        "----- scrape summary -----\n"
        f"pages_attempted : {scrape.pages_attempted}\n"
        f"pages_succeeded : {scrape.pages_succeeded}\n"
        f"pages_failed    : {scrape.pages_failed}\n"
        f"raw_listings    : {scrape.raw_listings}\n"
        f"after_filter    : {scrape.after_filter}\n"
        f"top_k_returned  : {scrape.top_k_returned}\n"
        f"duration_ms     : {scrape.duration_ms}"
    )
    hint = getattr(scrape, "budget_hint", None)
    if hint and hint.get("suggested_max_rent"):
        body += (
            "\nbudget_hint     : 该区可查 "
            f"{hint['district_pool_total']} 套，当前预算只覆盖 "
            f"{hint['available_under_budget']} 套；放宽到 "
            f"{hint['suggested_max_rent']} 元可看到 {hint['suggested_count']} 套"
        )
    # v2.9：把「给不满」的真实原因说出来。是本轮翻页上限到了，还是这个区
    # 本来就只有这么多？不说清楚，用户只会以为我们没抓到。
    ceiling = getattr(scrape, "district_unique", 0)
    exhausted = bool(getattr(scrape, "pool_exhausted", False))
    if ceiling and exhausted and (
        top_k is None or scrape.top_k_returned < top_k
    ):
        body += (
            f"\npool_ceiling    : 本数据源该区共 {ceiling} 套房源，已翻至本轮上限"
            f"（页数/时间预算用尽）——这不是“没抓到”，是该区在数据源里就这么多"
        )
    return body


@app.command("recommend")
def recommend_cmd(
    city: Optional[str] = typer.Option(
        None,
        "--city",
        help="城市（必填，2~20 chars）。示例：杭州 / 上海",
    ),
    district: Optional[str] = typer.Option(
        None,
        "--district",
        help="行政区（必填，2~30 chars）。示例：西湖区 / 浦东新区",
    ),
    max_rent: Optional[int] = typer.Option(
        None,
        "--max-rent",
        help="最高月租（必填，1~99999）。",
    ),
    deposit: Optional[str] = typer.Option(
        None,
        "--deposit",
        help="押金偏好：yfy1 / yfy3 / yfy2_1 / none",
    ),
    room: Optional[str] = typer.Option(
        None,
        "--room",
        help="房型偏好：整租 / 合租",
    ),
    top_k: int = typer.Option(
        DEFAULT_TOP_K,
        "--top-k",
        help=f"Top-K（1~{MAX_TOP_K}，默认 {DEFAULT_TOP_K}）",
    ),
    tier: Optional[str] = typer.Option(
        None,
        "--tier",
        help=(
            "抓取档位（快/慢权衡）：fast(8s) / normal(20s) / full(30s·默认) / "
            "max(45s)。翻得越深，稀缺行政区凑的套数越多。"
        ),
    ),
    sources: Optional[str] = typer.Option(
        None,
        "--sources",
        help=(
            "启用平台，逗号分隔：lianjia(贝壳/链家) / 58 / 5i5j(我爱我家) / "
            "anjuke(安居客·需显式 opt-in)。默认读 RENT_AGENT_SOURCES"
        ),
    ),
) -> None:
    """CLI 单次输出（M6）。"""
    settings = load_settings()
    configure_logging(settings.log_level)

    try:
        constraints = validate_input(
            {
                "city": city if city is not None else "",
                "district": district if district is not None else "",
                "max_rent": max_rent if max_rent is not None else 0,
                "deposit": deposit,
                "room": room,
                "top_k": top_k,
            }
        )
    except ValidationError as e:
        if e.field == "city":
            typer.echo(
                'Error: --city is required (e.g. --city "杭州")',
                err=True,
            )
        elif e.field == "district":
            typer.echo(
                'Error: --district is required (e.g. --district "西湖区")',
                err=True,
            )
        elif e.field == "max_rent":
            typer.echo(
                "Error: --max-rent is required and must be between 1 and 99999",
                err=True,
            )
        else:
            typer.echo(f"Error: --{e.field} {e.message}", err=True)
        raise typer.Exit(code=1)

    try:
        settings = settings_with_tier(load_settings(), tier)
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1)

    try:
        result = do_recommend(
            constraints,
            platforms=normalize_platforms(sources),
            settings=settings,
        )
    except ScrapeError as e:
        typer.echo(f"Error: {e.message}；请稍后重试", err=True)
        raise typer.Exit(code=2)
    except EmptyResultError as e:
        typer.echo(f"Warning: {e.message}", err=True)
        raise typer.Exit(code=0)

    rows = [
        (
            r.rank,
            r.source_platform,
            r.district,
            r.title,
            r.monthly_rent,
            r.area_room,
            r.reason,
        )
        for r in result.recommendations
    ]
    typer.echo(_format_table(rows))
    typer.echo("")
    typer.echo(
        f"查询范围：{constraints.city} · {constraints.district}"
        f"（只看该区，其它区已剔除）；命中 {result.scrape.after_filter} / "
        f"{result.scrape.raw_listings} 条"
    )
    typer.echo(_format_summary(result.scrape, constraints.top_k))
    typer.echo(_format_sources(result.scrape.sources))


@app.callback()
def main() -> None:
    """HomeScout 根回调；版本信息从 ``rent_agent.__version__`` 获取（无独立 --version 标志）。"""


@app.command()
def serve(
    port: int = typer.Option(8765, min=1024, max=65535, help="本机网页端口"),
    env_file: Optional[Path] = typer.Option(None, exists=True, dir_okay=False, help="显式加载 HomeScout 环境变量文件"),
) -> None:
    """在本机启动 HomeScout 网页与 API。"""
    import uvicorn
    from dotenv import load_dotenv
    from rent_agent.web import create_app

    if env_file is not None:
        load_dotenv(env_file, override=False)
    uvicorn.run(create_app(), host="127.0.0.1", port=port)


if __name__ == "__main__":
    app()

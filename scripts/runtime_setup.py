"""Task-local setup helpers; secrets are environment references only."""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import tarfile
from pathlib import Path

import httpx

PINNED_SHA = '0efd95568d85afe304e7efb960941e5831fde503'


def prepare_config(runtime: Path, template: Path) -> Path:
    runtime.mkdir(parents=True, exist_ok=True)
    target = runtime / 'config.yaml'
    try:
        with target.open('x', encoding='utf-8') as output:
            output.write(template.read_text(encoding='utf-8'))
    except FileExistsError:
        pass
    return target


def install_pnpm(upstream: Path, tools: Path) -> Path:
    version = json.loads((upstream / 'frontend/package.json').read_text(encoding='utf-8'))['packageManager'].split('@')[1].split('+')[0]
    target = tools / ('pnpm-' + version)
    executable = target / 'package/bin/pnpm.cjs'
    if executable.exists():
        return executable
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        metadata = client.get(f'https://registry.npmjs.org/pnpm/{version}')
        metadata.raise_for_status()
        dist = metadata.json()['dist']
        archive = client.get(dist['tarball'])
        archive.raise_for_status()
        algorithm, expected = dist['integrity'].split('-', 1)
        if algorithm != 'sha512' or base64.b64encode(hashlib.sha512(archive.content).digest()).decode() != expected:
            raise RuntimeError('pnpm package integrity mismatch')
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(archive.content)) as package:
            package.extractall(target, filter='data')
    if not executable.exists():
        raise RuntimeError('Pinned pnpm binary missing')
    return executable


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--tools', type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    prepare_config(args.runtime, root / 'deerflow/config.example.yaml')
    print(install_pnpm(args.upstream, args.tools))


if __name__ == '__main__':
    main()

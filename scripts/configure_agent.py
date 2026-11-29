"""Idempotently import an official, user-scoped custom-agent package."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx


def configure(client: httpx.Client, package: dict):
    response = client.get('/api/agents/rental/export')
    if response.status_code == 404:
        response = client.post('/api/agents/import', json=package)
        response.raise_for_status()
    else:
        response.raise_for_status()
        existing = response.json()['agent']
        keys = ('name', 'model', 'tool_groups', 'skills', 'mcp_plugins', 'allowed_subagents', 'memory_enabled')
        mismatches = [key for key in keys if existing.get(key) != package['agent'][key]]
        if mismatches:
            raise RuntimeError('Existing rental agent differs; preserve it and review: ' + ', '.join(mismatches))
        if existing.get('display_name') == '租房助手' and package['agent']['display_name'] != '租房助手':
            updated = client.put('/api/agents/rental', json={'display_name': package['agent']['display_name']})
            updated.raise_for_status()
            return updated.json()
    result = response.json()
    return result.get('agent', result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--gateway', default='http://127.0.0.1:8001')
    args = parser.parse_args()
    package = json.loads((Path(__file__).resolve().parents[1] / 'deerflow/rental-agent.json').read_text(encoding='utf-8'))
    with httpx.Client(base_url=args.gateway, timeout=30, trust_env=False) as client:
        result = configure(client, package)
    print(json.dumps({'registered': result['name']}, ensure_ascii=False))


if __name__ == '__main__':
    main()

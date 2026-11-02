#!/usr/bin/env python3
"""List/download an individual loaded viewer part without server exports."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from onshape_native.service import Service
from onshape_native.viewer_mesh import run

async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url')
    parser.add_argument('--tab-id', type=int)
    parser.add_argument('--snapshot', default='')
    parser.add_argument('--part-index', type=int, default=0)
    args = parser.parse_args()
    service = Service()
    try:
        result = await run(service, args.url, 'download' if args.snapshot else 'list', args.tab_id, args.snapshot, args.part_index)
        print(json.dumps(result, indent=2))
    finally:
        await service.client.close()

if __name__ == '__main__':
    asyncio.run(main())

#!/usr/bin/env python3
"""
Fetch and display jsdelivr stats for wayfinder files.

Shows request counts for each file in the adobe-commerce/wayfinder package.

Usage:
  python3 scripts/check-stats.py              # text table
  python3 scripts/check-stats.py --json       # raw JSON output
  python3 scripts/check-stats.py --top N      # show top N files only
"""

import argparse
import json
import sys
from datetime import datetime

try:
    import urllib.request
    import urllib.error
except ImportError:
    print("Error: urllib not available", file=sys.stderr)
    sys.exit(1)


def fetch_stats():
    """Fetch file stats from jsdelivr API."""
    url = "https://data.jsdelivr.com/v1/stats/packages/gh/adobe-commerce/wayfinder@main/files"

    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            data = json.loads(response.read().decode('utf-8'))
        return data
    except urllib.error.URLError as e:
        print(f"Error: Failed to fetch data from jsdelivr API: {e}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"Error: Failed to parse API response: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: Unexpected error: {e}", file=sys.stderr)
        sys.exit(1)


def parse_files(data):
    """Extract and sort file stats."""
    files = data if isinstance(data, list) else data.get('files', [])

    for file_info in files:
        hits = file_info.get('hits', {})
        file_info['requests'] = hits.get('total', 0) if isinstance(hits, dict) else 0

    return sorted(files, key=lambda x: x.get('requests', 0), reverse=True)


def print_json(files):
    """Print raw JSON data."""
    print(json.dumps(files, indent=2))


def print_text_stats(files, top_n=None):
    """Print text-based statistics."""
    if top_n:
        files = files[:top_n]

    total_requests = sum(f.get('requests', 0) for f in files)

    print(f"Wayfinder jsdelivr Stats")
    print(f"{'=' * 70}")
    print(f"Total requests: {total_requests:,}")
    print(f"Files: {len(files)}")
    print(f"Fetched: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()

    if not files:
        print("No file data available.")
        return

    print(f"{'File':<50} {'Requests':>10} {'%':>6}")
    print(f"{'-' * 70}")

    for file_info in files:
        filename = file_info.get('name', 'unknown')
        requests = file_info.get('requests', 0)
        percentage = (requests / total_requests * 100) if total_requests > 0 else 0

        print(f"{filename:<50} {requests:>10,} {percentage:>5.1f}%")




def main():
    parser = argparse.ArgumentParser(
        description='Fetch and display jsdelivr stats for wayfinder files'
    )
    parser.add_argument('--json', action='store_true',
                        help='Output raw JSON')
    parser.add_argument('--top', type=int, metavar='N',
                        help='Show only top N files')

    args = parser.parse_args()

    print("Fetching wayfinder stats from jsdelivr...", file=sys.stderr)
    data = fetch_stats()
    files = parse_files(data)

    if args.json:
        print_json(files)
    else:
        print_text_stats(files, args.top)


if __name__ == '__main__':
    main()

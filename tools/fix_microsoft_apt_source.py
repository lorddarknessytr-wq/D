#!/usr/bin/env python3
"""Patch both TLP GitHub Actions workflows to ignore the broken Microsoft APT feed.

This changes only the FFmpeg fallback block in the two current workflow files.
It deliberately fails closed if the expected block is missing or ambiguous.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = (
    Path('.github/workflows/telegram-bot.yml'),
    Path('.github/workflows/youtube-download.yml'),
)

OLD_BLOCK = """            else
              sudo apt-get update
              sudo apt-get install -y ffmpeg
            fi
"""

NEW_BLOCK = """            else
              echo "FFmpeg/FFprobe are missing; preparing Ubuntu-only-safe APT update."
              # The hosted Ubuntu image may contain a broken Microsoft feed that
              # returns HTTP 403. TLP does not install anything from that feed.
              # Disable only source-definition files that actually reference it.
              while IFS= read -r -d '' source_file; do
                if sudo grep -qiE 'packages\\.microsoft\\.com' "$source_file"; then
                  echo "Temporarily disabling unrelated Microsoft APT source: $source_file"
                  sudo mv "$source_file" "${source_file}.disabled-tlp"
                fi
              done < <(sudo find /etc/apt -maxdepth 3 -type f \\
                \\( -name '*.list' -o -name '*.sources' -o -name 'sources.list' \\) -print0)

              # Retry Ubuntu repository metadata downloads; Microsoft sources are
              # now excluded, while the standard Ubuntu repositories stay enabled.
              sudo apt-get -o Acquire::Retries=3 -o Acquire::https::Timeout=30 update
              sudo apt-get install -y --no-install-recommends ffmpeg
            fi
"""


def patch_text(path: Path, content: str) -> tuple[str, str]:
    """Return (updated_text, status), without writing to disk."""
    if NEW_BLOCK in content:
        return content, 'already-fixed'
    count = content.count(OLD_BLOCK)
    if count != 1:
        raise RuntimeError(
            f'{path}: expected exactly one original FFmpeg APT block, found {count}. '
            'No file was changed. Please check the workflow version before retrying.'
        )
    return content.replace(OLD_BLOCK, NEW_BLOCK, 1), 'patched'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='validate both files without editing')
    parser.add_argument('--self-test', action='store_true', help='run offline regression tests')
    args = parser.parse_args()

    if args.self_test:
        sample, status = patch_text(Path('workflow.yml'), OLD_BLOCK)
        assert status == 'patched'
        assert 'packages\\.microsoft\\.com' in sample
        assert 'Acquire::Retries=3' in sample
        assert 'sudo apt-get install -y --no-install-recommends ffmpeg' in sample
        repeated, repeated_status = patch_text(Path('workflow.yml'), sample)
        assert repeated_status == 'already-fixed' and repeated == sample
        try:
            patch_text(Path('workflow.yml'), OLD_BLOCK + OLD_BLOCK)
        except RuntimeError:
            pass
        else:
            raise AssertionError('ambiguous block should fail closed')
        print('APT hotfix self-tests passed')
        return 0

    staged: dict[Path, tuple[str, str]] = {}
    try:
        # Read and validate all target files first. This prevents half-patching
        # the repository when one workflow is different from the expected version.
        for relative in TARGETS:
            path = ROOT / relative
            if not path.is_file():
                raise RuntimeError(f'Required workflow file not found: {relative}')
            original = path.read_text(encoding='utf-8')
            updated, status = patch_text(relative, original)
            staged[path] = (updated, status)

        if args.check:
            for path, (_, status) in staged.items():
                print(f'{path.relative_to(ROOT)}: {status}')
            return 0

        changed = []
        for path, (updated, status) in staged.items():
            if status == 'patched':
                temporary = path.with_suffix(path.suffix + '.tlp-tmp')
                temporary.write_text(updated, encoding='utf-8', newline='\n')
                temporary.replace(path)
                changed.append(path.relative_to(ROOT).as_posix())
            print(f'{path.relative_to(ROOT)}: {status}')

        if changed:
            print('Updated workflows:')
            for item in changed:
                print(f'  - {item}')
        else:
            print('Both workflows already contain the APT fix; no changes were needed.')
        return 0
    except Exception as exc:  # provide a clear GitHub Actions failure message
        print(f'APT hotfix failed safely: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

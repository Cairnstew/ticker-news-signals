#!/usr/bin/env python3
"""Install a Jupyter kernelspec pinned to this project's interpreter.

Zed discovers notebook kernels via ``jupyter kernelspec list``. A virtualenv
ships a ``python3`` spec whose ``argv`` is a bare ``python`` resolved through
``PATH`` — so which interpreter actually runs depends on how the editor was
launched, and a notebook cell can quietly import a different
``ticker-news-signals`` (or none at all) than the one under test.

This writes a spec whose ``argv`` names the project interpreter by **absolute
path**, so the kernel is correct regardless of ``PATH``. The spec also pins
``PYTHONPATH`` to the checkout, because the kernel is launched by the owning
editor/server (which need not have run ``.envrc``) and must be able to
``import ticker_news_signals`` from any working directory:

* ``.direnv/python`` when direnv has loaded the flake shell (the primary
  workflow; ``.envrc`` keeps that symlink current), else
* ``.venv/bin/python`` when a virtualenv exists (the pip workflow), else
* the interpreter running this script.

The spec lands in the Jupyter user data directory rather than inside
``.venv/``, which may be deleted at any time.

    python tools/install_kernel.py
    python tools/install_kernel.py --python .direnv/python \
        --display-name "ticker-news-signals (nix dev shell)"

Re-run it after recreating the virtualenv; ``.envrc`` also refreshes it on
every load. The *spec name* stays ``ticker-news-signals`` because editor
settings (``.zed/settings.json``) select kernels by name, not display name.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

KERNEL_NAME = "ticker-news-signals"
DISPLAY_NAME = "ticker-news-signals"

ROOT = Path(__file__).resolve().parent.parent
DIRENV_PYTHON = ROOT / ".direnv" / "python"
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"


def target_python(explicit: str | None = None) -> Path:
    """The interpreter the kernel should run.

    Precedence: ``--python``, then the virtualenv this process runs from (an
    explicit pip workflow), then the direnv symlink (the flake dev shell),
    then ``.venv``, then this process.
    """
    if explicit:
        # Absolute, but do not follow the symlink: a stable `.direnv/python`
        # path keeps working when the flake env is rebuilt.
        return Path(explicit).expanduser().absolute()
    if sys.prefix != sys.base_prefix:
        return Path(sys.executable)
    if DIRENV_PYTHON.exists():
        return DIRENV_PYTHON
    if VENV_PYTHON.exists():
        return VENV_PYTHON
    return Path(sys.executable)


def user_data_dir() -> Path:
    """The Jupyter data dir whose ``kernels/`` subdir Jupyter (and Zed) scans.

    Precedence: ``JUPYTER_DATA_DIR`` env, then a project-local ``.jupyter-data``
    directory (git-ignored) when it exists, then the per-user default.
    """
    override = os.environ.get("JUPYTER_DATA_DIR")
    if override:
        return Path(override) / "kernels"
    local = ROOT / ".jupyter-data"
    if local.is_dir():
        return local / "kernels"
    return Path.home() / ".local" / "share" / "jupyter" / "kernels"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the project kernelspec.")
    parser.add_argument(
        "--python",
        default=None,
        help="interpreter for the kernel (default: .direnv/python, then .venv, then this one)",
    )
    parser.add_argument(
        "--display-name",
        default=DISPLAY_NAME,
        help=f"label shown in kernel pickers (default: {DISPLAY_NAME!r})",
    )
    args = parser.parse_args(argv)

    python = target_python(args.python)
    if not python.exists():
        print(f"interpreter not found: {python}", file=sys.stderr)
        return 1

    target = user_data_dir() / KERNEL_NAME
    spec = {
        "argv": [str(python), "-m", "ipykernel_launcher", "-f", "{connection_file}"],
        "display_name": args.display_name,
        "language": "python",
        # The kernel is launched by whatever server/editor owns the kernelspec,
        # not by `.envrc`, so the checkout must be importable explicitly. This
        # also overrides any stale PYTHONPATH inherited from another project.
        "env": {"PYTHONPATH": str(ROOT)},
        "metadata": {"debugger": True},
    }
    text = json.dumps(spec, indent=1) + "\n"
    spec_path = target / "kernel.json"
    if spec_path.is_file() and spec_path.read_text() == text:
        return 0  # already current; keep direnv reloads quiet

    target.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(text)

    print(f"installed kernelspec {KERNEL_NAME!r} -> {python}")
    print(f"  {spec_path}")

    # ipykernel is what actually launches; warn early rather than at cell 1.
    import importlib.util

    if importlib.util.find_spec("ipykernel") is None:
        print(
            "warning: ipykernel is not importable in this environment; "
            'install it (pip install -e ".[dev]" or `nix develop`)',
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

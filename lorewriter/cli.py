from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from .harness import NovelHarness
from .llm import OpenAIChatClient
from .monitor import ConsoleMonitor, JsonlMonitor, NullMonitor
from .progress import ProgressStore, file_sha256
from .splitter import split_file
from .state import StateStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lorewriter",
        description="Read every chapter of a TXT novel in order and build continuation, role-play, or fanfiction lore.",
    )
    parser.add_argument("novel", type=Path, nargs="?", help="UTF-8 plain-text novel (optional with --web)")
    parser.add_argument("--web", action="store_true", help="launch the local browser UI instead of the TUI")
    parser.add_argument("--port", type=int, default=8765, help="local Web UI port (default: 8765)")
    target_mode = parser.add_mutually_exclusive_group()
    target_mode.add_argument(
        "--roleplay",
        metavar="CHARACTER",
        help="build lore for role-playing this character (default: continuation-focused)",
    )
    target_mode.add_argument(
        "--rewrite",
        action="store_true",
        help="build global fanfiction lore: world encyclopedia and all important characters",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("lore-output"),
        help="directory containing worldbook.json and characters.json",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("LOREWRITER_MODEL", "gpt-4o-mini"),
        help="chat model name (default: LOREWRITER_MODEL or gpt-4o-mini)",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("OPENAI_BASE_URL"),
        help="optional OpenAI-compatible API base URL",
    )
    parser.add_argument(
        "--api-key",
        default=os.getenv("OPENAI_API_KEY"),
        help="API key (default: OPENAI_API_KEY)",
    )
    parser.add_argument("--encoding", default="utf-8")
    parser.add_argument(
        "--instruction",
        default="提取本章新增或确认的世界观和角色信息。",
        help="additional instruction included in every chapter prompt",
    )
    parser.add_argument(
        "--max-tool-rounds",
        type=int,
        default=8,
        help="maximum model/tool turns per chapter",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=4,
        help="retries for transient API/network errors (default: 4)",
    )
    parser.add_argument(
        "--retry-base-delay",
        type=float,
        default=1.0,
        help="initial exponential backoff delay in seconds",
    )
    parser.add_argument(
        "--retry-max-delay",
        type=float,
        default=30.0,
        help="maximum exponential backoff delay in seconds",
    )
    parser.add_argument(
        "--monitor",
        choices=("tui", "text", "jsonl", "quiet"),
        default="tui",
        help="live monitoring interface (default: tui)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="only print detected chapters; do not call the model",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.web:
        from .web import serve

        return serve(
            {**vars(args), "novel_path": args.novel, "lore_dir": args.output_dir, "initial_view": "extract"},
            port=args.port,
        )
    if args.novel is None:
        parser.error("the following arguments are required: novel (unless --web is used)")
    roleplay_character = args.roleplay.strip() if args.roleplay is not None else None
    if args.roleplay is not None and not roleplay_character:
        print("--roleplay requires a non-empty character name", file=sys.stderr)
        return 2
    if not args.novel.is_file():
        print(f"novel file does not exist: {args.novel}", file=sys.stderr)
        return 2

    try:
        chapters = split_file(args.novel, encoding=args.encoding)
    except (OSError, UnicodeError) as exc:
        print(f"cannot read novel: {exc}", file=sys.stderr)
        return 2
    if not chapters:
        print("novel contains no text", file=sys.stderr)
        return 2

    if args.dry_run:
        for chapter in chapters:
            print(f"{chapter.index:04d}\t{chapter.title}\t{len(chapter.content)} chars")
        return 0

    if not args.api_key:
        print("missing API key: pass --api-key or set OPENAI_API_KEY", file=sys.stderr)
        return 2
    if args.max_tool_rounds < 1:
        print("--max-tool-rounds must be positive", file=sys.stderr)
        return 2
    if args.retries < 0 or args.retry_base_delay < 0 or args.retry_max_delay < 0:
        print("retry count and delays must not be negative", file=sys.stderr)
        return 2

    run_config = {
        "model": args.model,
        "base_url": args.base_url,
        "instruction": args.instruction,
        "max_tool_rounds": args.max_tool_rounds,
        "encoding": args.encoding,
    }
    if roleplay_character is not None:
        run_config["roleplay"] = roleplay_character
    if args.rewrite:
        run_config["rewrite"] = True
    try:
        progress = ProgressStore(
            args.output_dir,
            file_sha256(args.novel),
            run_config,
            len(chapters),
        )
    except (OSError, ValueError) as exc:
        print(f"cannot load progress: {exc}", file=sys.stderr)
        return 2

    if args.monitor == "tui":
        from .tui import TuiMonitor

        async def run_in_tui() -> None:
            await harness.run(chapters)

        monitor = TuiMonitor(run_in_tui, len(chapters), progress.completed_count)
    else:
        monitor = {
            "text": ConsoleMonitor(),
            "jsonl": JsonlMonitor(),
            "quiet": NullMonitor(),
        }[args.monitor]

    store = StateStore(args.output_dir)
    client = OpenAIChatClient(args.api_key, args.model, args.base_url)
    harness = NovelHarness(
        client=client,
        store=store,
        monitor=monitor,
        instruction=args.instruction,
        max_tool_rounds=args.max_tool_rounds,
        progress=progress,
        max_retries=args.retries,
        retry_base_delay=args.retry_base_delay,
        retry_max_delay=args.retry_max_delay,
        roleplay_character=roleplay_character,
        rewrite=args.rewrite,
    )

    try:
        if args.monitor == "tui":
            asyncio.run(monitor.run_harness())
        else:
            asyncio.run(harness.run(chapters))
    except KeyboardInterrupt:
        print("\ninterrupted; progress and completed state remain on disk", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"harness failed: {exc}", file=sys.stderr)
        return 1

    if args.monitor == "text":
        print(f"\nState and progress written to {args.output_dir}")
    return 0

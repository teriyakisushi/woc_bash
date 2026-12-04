import os
import sys

from ..colors import C, cerr, eprint, interactive_input
from ..config import (load_config, prefix, search_enabled, search_settings,
                      spinner as spinner_enabled)
from ..llm import LLMError, StreamFilter, StreamMode, call_llm_messages_stream
from ..markdown import MarkdownStream
from ..prompts import SEARCH_HINT
from ..sanitize import strip_dsml
from ..ui import Spinner

CHAT_SYSTEM_PROMPT = """You are a helpful assistant.
Answer the user's questions in their language. Use Markdown when it improves
readability. Do not pretend that you can inspect files unless their
contents are provided.
"""

# 人工指定搜索内容的会话内命令（例如 `:search DeepSeek V4 发布`）。
SEARCH_COMMAND = ":search"


class _SearchGuard:
    """行首的 #SEARCH: 守卫：把它挡在屏幕和历史之外。

    llm.StreamFilter 只在流开头判模式。模型先说一段话、再另起一行写标记时，
    它会先锁死 COMMAND，标记随后当作正文上屏、还会写进历史，下一轮模型
    看到自己"搜过"却找不到结果，就会拒绝再搜。这里在行首扣住可能长成
    标记的字符：长成就吞掉整行和它后面的内容，长不成就立刻放行。
    """

    def __init__(self):
        self.hold = ""
        self.at_line_start = True
        self.hit = False

    def feed(self, text):
        """吃掉一段增量，返回可以上屏的部分。"""
        out = []
        for char in text:
            if self.hit:
                break
            if not self.at_line_start:
                out.append(char)
                if char == "\n":
                    self.at_line_start = True
                continue
            self.hold += char
            stripped = self.hold.lstrip(" \t")
            if stripped == StreamFilter.SEARCH_MARKER:
                self.hit = True
                self.hold = ""
                break
            if char == "\n":
                out.append(self.hold)      # 整行空白，不是标记
                self.hold = ""
                continue
            if StreamFilter.SEARCH_MARKER.startswith(stripped):
                continue                    # 还可能是标记前缀，先扣着
            out.append(self.hold)
            self.hold = ""
            self.at_line_start = False
        return "".join(out)

    def finish(self):
        """流结束时把还没长成标记的那截交出来。"""
        text, self.hold = self.hold, ""
        return "" if self.hit else text


def _stream_once(messages, cfg, alias, colors, status):
    """流式请求一轮并渲染，返回（上屏正文，流式模式，完整文本）。

    两个文本不一样，别混用：
    - 上屏正文 = 真正写给用户的内容，用于写历史/判断空回答；
    - 完整文本 = call_llm_messages_stream() 的返回值（即 StreamFilter.acc），
      以标记开头。标记本身会被过滤器吃掉、不会进 on_chunk —— 真实 SSE
      经常把 #SEARCH: 单独送一块，这时候拼接结果里根本没有标记，拿它解析
      搜索词就会得到空串。

    #SEARCH: 永远不当作正文本上屏：能不能搜由调用方决定，标记本身对用户
    没有意义。on_mode 必须先于 on_chunk 到达，否则标记后的第一段正文已经
    写进 stdout 了（见 woc/llm.py 里 _maybe_report_mode 的位置）。

    模型先说一段话、再另起一行写标记时，过滤器已经锁死 COMMAND，on_mode
    不会再来第二次；这种情况下由 _SearchGuard 在行首把标记截下来，并把
    mode 改成 SEARCH。
    """
    state = {"suppress": False, "mode": None}
    shown = []           # 真正上屏的正文：用于写历史、判断空回答
    guard = _SearchGuard()

    def write(text):
        sys.stdout.write(text)
        sys.stdout.flush()

    # write 拿到的就是该上屏的字节：完整行已带换行，长行里的半截没有。
    renderer = MarkdownStream(colors, write, sanitize=strip_dsml)
    spin = Spinner(f"[{alias}] Thinking", enabled=spinner_enabled(cfg))

    def emit(text):
        if not text:
            return
        if not status["started"]:
            status["started"] = True
            spin.stop()          # 先清掉 loading 行，再往 stdout 写正文
            write("\n" + colors("[assistant] ", C.GREEN, C.BOLD))
        shown.append(text)
        renderer.feed(text)

    def on_mode(mode):
        state["mode"] = mode
        if mode == StreamMode.SEARCH:
            state["suppress"] = True
            spin.stop()

    def on_chunk(text):
        if not text:
            return
        if state["suppress"]:
            return
        visible = guard.feed(text)
        if guard.hit:
            state["mode"] = StreamMode.SEARCH
            state["suppress"] = True
            spin.stop()
        emit(visible)

    spin.start()
    try:
        raw = call_llm_messages_stream(
            cfg=cfg, messages=messages, on_chunk=on_chunk, on_mode=on_mode
        )
    finally:
        spin.stop()

    if not guard.hit:
        emit(guard.finish())     # 行尾那截没长成标记，照常上屏
    renderer.finish()
    return strip_dsml("".join(shown)), state["mode"], strip_dsml(raw)


def _split_search(text):
    """在任意行首找 #SEARCH:，返回（搜索词，标记之后的正文）。

    搜索词取标记同一行的剩余部分；同一行没有，就往下取第一个非空行 ——
    模型偶尔把 query 写到标记的下一行，那不该变成空搜索词。后面的正文
    留着，不静默丢。
    """
    lines = (text or "").splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith(StreamFilter.SEARCH_MARKER):
            continue
        query = stripped[len(StreamFilter.SEARCH_MARKER):].strip()
        if not query:
            for later in lines[index + 1:]:
                if later.strip():
                    query = later.strip()
                    break
        return query, "\n".join(lines[index + 1:]).strip()
    return "", text


def _toggle_search(messages, alias, current, wanted):
    """会话内开关模型自主搜索：改的是 system prompt 里那段 hint。

    这一下改的是稳定前缀，本会话的前缀缓存会重建一次 —— 只影响这一次，
    换来的是"不想花钱/不想它联网"时不用重启进程。
    """
    if wanted == current:
        eprint(f'[{alias}] autonomous web search is already {"enabled" if current else "disabled"}',
               C.GREEN)
        return current

    content = messages[0]["content"]
    if wanted:
        if not content.endswith(SEARCH_HINT):
            messages[0]["content"] = content + SEARCH_HINT
        eprint(f"[{alias}] autonomous web search enabled (the prefix cache will be rebuilt once)", C.GREEN)
    else:
        if content.endswith(SEARCH_HINT):
            messages[0]["content"] = content[:-len(SEARCH_HINT)]
        eprint(f"[{alias}] autonomous web search disabled ({SEARCH_COMMAND} on re-enables it; {SEARCH_COMMAND} <query> still works)", C.GREEN)
    return wanted


def _answer(messages, cfg, alias, colors, search_on, settings, rollback=True,
            sources=None):
    """跑一轮回答；模型用 `#SEARCH:` 时最多续 `max_searches` 轮。

    messages 必须已经以 user 消息结尾。`rollback` 为真时，失败的回合会把最后
    那条 user 消息弹掉（保持历史干净）；`:search` 走的是 rollback=False ——
    已经花掉一次搜索，失败也把结果留在上下文里，用户再问一句就能用。
    """
    sources = list(sources or [])
    turns = 0
    while True:
        can_search = search_on and turns < settings["max_searches"]
        status = {"started": False}
        try:
            answer, mode, full = _stream_once(
                messages, cfg, alias, colors, status)
        except LLMError as exc:
            if status["started"]:
                sys.stdout.write("\n")
                sys.stdout.flush()
            if rollback:
                messages.pop()
            eprint(f"[{alias}] LLM call failed: {exc}",
                   C.RED)
            return False

        if mode == StreamMode.SEARCH and can_search:
            from ..search import describe, perform   # 延迟导入：默认路径不加载
            query, _tail = _split_search(full)
            hits, block, error = perform(query, cfg, alias)
            describe(alias, hits)      # 只有 WOC_DEBUG=1 时才真的打印
            if hits is None:
                eprint(f"[{alias}] search failed; the model will answer from its own knowledge: {error}", C.RED)
            # 成功/空结果都不刷屏：命中列表只在 WOC_DEBUG=1 时打印
            # （见 woc/search.py 的 describe）。用户看到的只有答案 + 一行来源。
            messages.append({
                "role": "assistant",
                "content": StreamFilter.SEARCH_MARKER + " " + query,
            })
            messages.append({"role": "user", "content": block})
            sources = hits or []
            turns += 1
            continue

        if mode == StreamMode.SEARCH:
            # 不能搜（关掉了 / 次数用尽）：标记已经压掉，别把 query 当答案回显。
            query, _tail = _split_search(full)
            if answer.strip():
                # 标记之前已经说了一段回答：它仍然有用，别连用户的提问一起丢掉。
                print()
                messages.append({"role": "assistant", "content": answer})
                if sources:
                    from ..search import print_sources       # 延迟导入：默认路径不加载
                    print_sources(alias, sources)
            elif rollback:
                messages.pop()
            if search_on:
                eprint(f'[{alias}] search limit reached for this turn ({settings["max_searches"]}); the model wanted to search: {query}', C.YELLOW)
            else:
                eprint(f"[{alias}] the model wanted to search ({query}) but autonomous search is off; use {SEARCH_COMMAND} on, or {SEARCH_COMMAND} <query> directly", C.YELLOW)
            return bool(answer.strip())

        if not answer.strip():
            if rollback:
                messages.pop()
            eprint(f"[{alias}] LLM returned no content", C.RED)
            return False

        print()
        messages.append({"role": "assistant", "content": answer})
        if sources:
            from ..search import print_sources       # 延迟导入：默认路径不加载
            print_sources(alias, sources)
        return True


def woc_chat_main(argv=None, name=None, via_woc=False):
    argv = argv or []
    cfg = load_config()
    name = name or prefix(cfg, "woc_chat_prefix")
    alias = prefix(cfg, "alias")

    # 搜索默认开启（模型自己判断要不要搜），只认开头的开关：
    # --no-search 关掉本会话的自主搜索；--search 强制打开（覆盖 [search] enabled）。
    args = list(argv)
    flag_search = None
    while args and args[0] in ("--search", "--no-search"):
        flag_search = args.pop(0) == "--search"
    search_on = flag_search if flag_search is not None else search_enabled(cfg)
    settings = search_settings(cfg)

    if args and args[0] in ("-h", "--help"):
        from .help import chat_help        # 延迟导入：正常路径不加载帮助文案
        chat_help(name, cfg, via_woc)
        raise SystemExit(0)

    one_shot = bool(args) and not sys.stdin.isatty()
    if not sys.stdin.isatty() and not args:
        # 非终端时交互输入会退化成 input()，管道内容会被当成下一轮问题。
        eprint(f"[{alias}] chat mode needs a terminal: standard input is not a terminal. Exiting.", C.RED)
        raise SystemExit(2)

    system_prompt = CHAT_SYSTEM_PROMPT
    if search_on:
        system_prompt += SEARCH_HINT
    messages = [
        {"role": "system", "content": system_prompt.replace("{name}", alias)},
    ]
    pending = " ".join(args) if args else None
    colors = C(sys.stdout)

    if search_on:
        eprint(f"[{alias}] web search is used when needed (disable with --no-search; {SEARCH_COMMAND} off also works)", C.GREEN)
    else:
        eprint(f"[{alias}] autonomous web search is off; {SEARCH_COMMAND} <query> still searches manually", C.GREEN)
    eprint(f"[{alias}] type :q to exit", C.GREEN)

    while True:
        if pending is not None:
            question = pending
            pending = None
            cerr(f"[user] {question}", C.MAGENTA, C.BOLD)
        else:
            try:
                question = interactive_input(
                    cerr("[user] ", C.MAGENTA, C.BOLD),
                    notice=lambda msg: eprint(
                        f"[{alias}] {msg}", C.YELLOW),
                ).strip()
            except (KeyboardInterrupt, EOFError):
                eprint(f"\n[{alias}] session ended", C.GREEN)
                return

        if not question:
            continue
        if question in (":q", "exit", "quit"):
            eprint(f"[{alias}] session ended", C.GREEN)
            return
        # 会话内命令按第一个词判断：:search / :search<空白>内容 都算，
        # 但 :searchfoo 不是（那是问题）。
        words = question.split(maxsplit=1)
        if words and words[0] == SEARCH_COMMAND:
            arg = question[len(SEARCH_COMMAND):].strip().lower()
            if arg in ("on", "off"):
                search_on = _toggle_search(messages, alias, search_on,
                                           arg == "on")
                if one_shot:
                    return
                continue
            from ..search import search_command     # 延迟导入：默认路径不加载
            # 搜到结果就直接让模型回答，不再要用户补一句"go ahead"。
            hits = search_command(question, messages, cfg, alias)
            if hits is not None:
                _answer(messages, cfg, alias, colors, search_on, settings,
                        rollback=False, sources=hits)
            if one_shot:
                return
            continue

        messages.append({"role": "user", "content": question})
        _answer(messages, cfg, alias, colors, search_on, settings)
        if one_shot:
            return


if __name__ == "__main__":
    woc_chat_main(sys.argv[1:])

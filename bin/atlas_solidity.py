# pyright: reportMissingImports=false
"""atlas extractor for stack = solidity. Runs under Slither's Python (not the host's).

    python atlas_solidity.py model  <root> <out.json>
    python atlas_solidity.py traces <root> <model.json> <wanted.json> <out.json>

'model' compiles <root> through Slither (crytic-compile drives forge/hardhat) and
writes the stack-agnostic model atlas renders:

    {"stack": "solidity",
     "modules": {<name>: {"kind", "path", "lines", "abstract",
                          "symbols": {<signature>: {"name", "kind", "visibility", "mutability",
                                                     "api", "selector", "lines", "hash"}},
                          "events": {<signature>: {"topic"}}, "errors": {<signature>: {"selector"}},
                          "storage": [{"name", "type", "slot", "offset"}]}},
     "edges": [{"from", "to", "kind"}]}       kind: inherits | uses | calls | creates

'traces' runs 'forge test --json -vvvv' for the wanted tests ({file: [test names]})
and decodes each Execution call tree with the model's selectors:

    [{"test": "<file>:<Contract>.<name>", "status", "calls": [
        {"depth", "from", "to", "fn", "kind", "ok", "events": [...], "error"}]}]

Everything here is deterministic: no LLM, only the compiler's view and the EVM's trace.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys

CHEATCODES = "0x7109709ecfa91a80626ff3989d68f67f5b1dd12d"
CONSOLE = "0x000000000000000000636f6e736f6c652e6c6f67"
CREATE2_DEPLOYER = "0x4e59b44847b379578588920ca78fbf26c0b4956c"
MAX_DEPTH = 6
MAX_CALLS = 80
# vm.prank / vm.startPrank and their overloads (tx.origin, delegatecall variants):
# the first argument is the sender. Selectors computed lazily (keccak needs pycryptodome).
PRANK_SIGS = {
    "once": ["prank(address)", "prank(address,address)", "prank(address,bool)", "prank(address,address,bool)"],
    "start": [
        "startPrank(address)",
        "startPrank(address,address)",
        "startPrank(address,bool)",
        "startPrank(address,address,bool)",
    ],
    "stop": ["stopPrank()"],
}
PRANK_OPS: dict[str, str] = {}


def keccak_hex(text: str) -> str:
    from Crypto.Hash import keccak  # pycryptodome, a Slither dependency

    return "0x" + keccak.new(digest_bits=256, data=text.encode()).hexdigest()


def source_of(sm) -> str:
    try:
        with open(sm.filename.absolute, "rb") as f:
            f.seek(sm.start)
            return f.read(sm.length).decode(errors="replace")
    except OSError:
        return ""


def body_hash(sm) -> str:
    """A whitespace- and comment-insensitive hash of a definition's source."""
    text = source_of(sm)
    text = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"\s+", "", text)
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def lines_of(sm) -> list[int]:
    lines = list(sm.lines) if sm.lines else []
    return [lines[0], lines[-1]] if lines else [0, 0]


def rel_path(path: str, root: str) -> str:
    """Path relative to the snapshot root. Symlinked dirs (submodules) resolve
    outside it ('../...'), which atlas classifies as external."""
    real_root = os.path.realpath(root)
    full = path if os.path.isabs(path) else os.path.join(real_root, path)
    return os.path.relpath(os.path.realpath(full), real_root)


def mutability(f) -> str:
    if f.pure:
        return "pure"
    if f.view:
        return "view"
    return "payable" if f.payable else "nonpayable"


def module_key(c, names: dict[str, int]) -> str:
    """Contract names are unique in most projects; on a clash, qualify with the path."""
    if names.get(c.name, 0) > 1:
        return f"{c.name}@{c.source_mapping.filename.relative}"
    return c.name


def extract_model(root: str) -> dict:
    from slither import Slither
    from slither.core.declarations import Contract
    from slither.slithir.operations import HighLevelCall, LibraryCall, NewContract

    os.chdir(root)
    sl = Slither(".", foundry_compile_all=True, hardhat_ignore_compile=False)
    contracts = list(sl.contracts)
    names: dict[str, int] = {}
    for c in contracts:
        names[c.name] = names.get(c.name, 0) + 1
    key = {id(c): module_key(c, names) for c in contracts}
    by_name = {c.name: c for c in contracts}

    modules: dict[str, dict] = {}
    edges: set[tuple[str, str, str]] = set()
    for c in contracts:
        me = key[id(c)]
        sm = c.source_mapping
        symbols: dict[str, dict] = {}
        for f in list(c.functions_declared) + list(c.modifiers_declared):
            ftype = getattr(f.function_type, "name", "NORMAL") if hasattr(f, "function_type") else "MODIFIER"
            if ftype == "CONSTRUCTOR_VARIABLES" or ftype == "CONSTRUCTOR_CONSTANT_VARIABLES":
                continue
            is_modifier = f in c.modifiers_declared
            kind = (
                "modifier"
                if is_modifier
                else {"CONSTRUCTOR": "constructor", "FALLBACK": "fallback", "RECEIVE": "receive"}.get(ftype, "function")
            )
            api = not is_modifier and f.visibility in ("public", "external") and kind == "function"
            # Constructor/fallback/receive are keyed by kind, so a new parameter list
            # reads as 'changed', not as one removed and one added.
            sig = f.solidity_signature if kind == "function" else (f.full_name if is_modifier else kind)
            symbols[sig] = {
                "name": f.name,
                "display": f.full_name,
                "kind": kind,
                "visibility": f.visibility,
                "mutability": "" if is_modifier else mutability(f),
                "api": api,
                "selector": keccak_hex(sig)[:10] if api else "",
                "lines": lines_of(f.source_mapping),
                "hash": body_hash(f.source_mapping),
            }
            for ir in f.slithir_operations if not is_modifier else []:
                target, ekind = None, ""
                if isinstance(ir, LibraryCall):
                    target, ekind = ir.destination, "uses"
                elif isinstance(ir, HighLevelCall):
                    t = getattr(ir.destination, "type", None)
                    target, ekind = getattr(t, "type", None), "calls"
                elif isinstance(ir, NewContract):
                    target, ekind = by_name.get(str(ir.contract_name)), "creates"
                if isinstance(target, Contract) and id(target) in key and target is not c:
                    edges.add((me, key[id(target)], ekind))
        for v in c.state_variables_declared:
            if v.visibility == "public":
                sig = v.solidity_signature
                symbols[sig] = {
                    "name": v.name,
                    "kind": "getter",
                    "visibility": "public",
                    "mutability": "view",
                    "api": True,
                    "selector": keccak_hex(sig)[:10],
                    "lines": lines_of(v.source_mapping),
                    "hash": body_hash(v.source_mapping),
                }
            t = getattr(v.type, "type", None)
            if isinstance(t, Contract) and id(t) in key and t is not c:
                edges.add((me, key[id(t)], "holds"))
        for parent in c.immediate_inheritance:
            if id(parent) in key:
                edges.add((me, key[id(parent)], "inherits"))
        for libs in c.using_for_complete.values():
            for lib_type in libs:
                t = getattr(lib_type, "type", None)
                if isinstance(t, Contract) and id(t) in key:
                    edges.add((me, key[id(t)], "uses"))
        storage = []
        if c.contract_kind == "contract" and not c.is_abstract:
            for v in c.storage_variables_ordered:
                try:
                    slot, offset = c.compilation_unit.storage_layout_of(c, v)
                except (KeyError, AttributeError):
                    continue
                storage.append({"name": v.name, "type": str(v.type), "slot": int(slot), "offset": int(offset)})
        modules[me] = {
            "kind": c.contract_kind,
            "abstract": bool(getattr(c, "is_abstract", False)),
            "path": rel_path(sm.filename.absolute or sm.filename.relative, root),
            "lines": lines_of(sm),
            "symbols": symbols,
            "events": {e.full_name: {"topic": keccak_hex(e.full_name)} for e in c.events_declared},
            "errors": {e.full_name: {"selector": keccak_hex(e.full_name)[:10]} for e in c.custom_errors_declared},
            "storage": storage,
        }
    # 'holds' (a state variable typed as another contract) is a dependency even
    # when nothing calls it yet; fold it into 'calls' when both exist.
    final = set()
    for a, b, k in edges:
        if k == "holds" and (a, b, "calls") in edges:
            continue
        final.add((a, b, "calls" if k == "holds" else k))
    return {
        "stack": "solidity",
        "modules": modules,
        "edges": [{"from": a, "to": b, "kind": k} for a, b, k in sorted(final)],
    }


# ---- traces -----------------------------------------------------------------


def decode_tables(model: dict) -> tuple[dict, dict, dict]:
    """selector -> [(module, signature)], topic -> event name, error selector -> error signature."""
    sels: dict[str, list[tuple[str, str]]] = {}
    topics: dict[str, str] = {}
    errors: dict[str, str] = {}
    for mname, m in model["modules"].items():
        for sig, s in m["symbols"].items():
            if s.get("selector"):
                sels.setdefault(s["selector"], []).append((mname, sig))
        for sig, e in m["events"].items():
            topics[e["topic"]] = sig.split("(")[0]
        for sig, e in m["errors"].items():
            errors[e["selector"]] = sig
    errors["0x08c379a0"] = "Error(string)"
    errors["0x4e487b71"] = "Panic(uint256)"
    return sels, topics, errors


def deployable(model: dict) -> set[str]:
    """Contracts that can exist at an address: not interfaces, libraries or abstract ones."""
    return {n for n, m in model["modules"].items() if m.get("kind") == "contract" and not m.get("abstract")}


def foundry_out(root: str) -> str:
    """The artifacts dir: foundry.toml's default-profile 'out' (default 'out')."""
    try:
        text = open(os.path.join(root, "foundry.toml")).read()
    except OSError:
        return os.path.join(root, "out")
    profile = text.split("[profile.default]", 1)[-1].split("\n[", 1)[0]
    m = re.search(r"""^\s*out\s*=\s*["']([^"']+)["']""", profile, re.M)
    return os.path.join(root, m.group(1) if m else "out")


def load_codes(root: str) -> list[tuple[str, str]]:
    """(creation bytecode, contract name) for every compiled artifact, longest code first.
    Init code in a trace's CREATE is this bytecode plus ABI-encoded constructor args."""
    by_code: dict[str, set[str]] = {}
    for dirpath, _, files in os.walk(foundry_out(root)):
        if os.path.basename(dirpath) == "build-info":
            continue
        for f in files:
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(dirpath, f)) as fh:
                    obj = ((json.load(fh).get("bytecode") or {}).get("object") or "").lower()
            except (OSError, ValueError, AttributeError):
                continue
            if len(obj) > 2 and "__$" not in obj:  # skip empty and unlinked (library placeholder) code
                by_code.setdefault(obj if obj.startswith("0x") else "0x" + obj, set()).add(f.split(".")[0])
    return sorted(((c, sorted(n)[0]) for c, n in by_code.items()), key=lambda x: (-len(x[0]), x[1]))


def created_names(traces, codes: list[tuple[str, str]]) -> dict[str, str]:
    """address -> contract name, for every successful CREATE in any phase whose init code
    starts with a compiled artifact's bytecode (exact match: same build)."""
    names: dict[str, str] = {}
    for _, body in traces:
        for node in body.get("arena") or []:
            t = node["trace"]
            if not t.get("kind", "").startswith("CREATE") or not t.get("success", True):
                continue
            data = (t.get("data") or "").lower()
            for code, name in codes:
                if data.startswith(code):
                    names[t["address"].lower()] = name
                    break
    return names


BATCH = int(os.environ.get("ATLAS_TRACE_BATCH") or "4")
CTX: dict = {"codes": [], "deployable": set()}  # set once per run_traces


def run_traces(root: str, model: dict, wanted: dict[str, list[str]]) -> list[dict]:
    """wanted: {path: ["<Contract>.<test>"]}.

    'forge test --json -vvvv' keeps every trace in memory, deployment bytecode
    included; a file of deep end-to-end tests in one run gets forge OOM-killed.
    So each run is one contract (--match-contract: inherited copies elsewhere
    don't run) and at most BATCH tests. A run that fails, or a test it doesn't
    report, becomes an 'error' entry: never a silently missing diagram."""
    sels, topics, errors = decode_tables(model)
    out: list[dict] = []
    # One full compilation, and no sparse (per --match-path) ones after it: each
    # partial build adds a build-info file, and tools reading them (OpenZeppelin
    # Foundry Upgrades validates via FFI in setUp) reject partial or duplicate ones.
    os.environ["FOUNDRY_SPARSE_MODE"] = "false"
    built = subprocess.run(["forge", "build"], cwd=root, text=True, capture_output=True)
    if built.returncode != 0:
        why = f"forge build failed in the snapshot:\n{(built.stderr or built.stdout)[-1500:]}"
        return [
            {"test": f"{p}:{t}", "status": "error", "error": why, "calls": []} for p, ts in wanted.items() for t in ts
        ]
    CTX["codes"] = load_codes(root)
    CTX["deployable"] = deployable(model)
    for op, sigs in PRANK_SIGS.items():
        for sig in sigs:
            PRANK_OPS[keccak_hex(sig)[:10]] = op
    for path, tests in sorted(wanted.items()):
        by_contract: dict[str, list[str]] = {}
        for t in sorted(set(tests)):
            contract, name = t.split(".", 1)
            by_contract.setdefault(contract, []).append(name)
        for contract, names in sorted(by_contract.items()):
            for i in range(0, len(names), BATCH):
                batch = names[i : i + BATCH]
                out += trace_batch(root, path, contract, batch, sels, topics, errors)
    return out


def trace_batch(root, path, contract, names, sels, topics, errors) -> list[dict]:
    pattern = "^(" + "|".join(re.escape(n) for n in names) + r")\("
    proc = subprocess.run(
        [
            "forge", "test", "--json", "-vvvv", "--match-path", path,
            "--match-contract", f"^{re.escape(contract)}$", "--match-test", pattern,
        ],
        cwd=root,
        text=True,
        capture_output=True,
    )  # fmt: skip
    key = {n: f"{path}:{contract}.{n}" for n in names}

    def failed(why: str) -> list[dict]:
        return [{"test": key[n], "status": "error", "error": why, "calls": []} for n in names]

    if proc.returncode < 0:
        sig = -proc.returncode
        hint = " (killed: likely out of memory; lower ATLAS_TRACE_BATCH or 'atlas_trace_batch')" if sig == 9 else ""
        return failed(f"forge was killed by signal {sig}{hint}\n{proc.stderr[-1500:]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return failed(f"forge exited {proc.returncode} without JSON results:\n{(proc.stderr or proc.stdout)[-1500:]}")
    found: dict[str, dict] = {}
    for suite, result in data.items():
        if suite.split(":")[-1] != contract:
            continue
        for tname, r in result.get("test_results", {}).items():
            name = tname.split("(")[0]
            if name not in key:
                continue
            labels = {a.lower(): n for a, n in (r.get("labeled_addresses") or {}).items()}
            found[name] = {
                "test": key[name],
                "status": r.get("status", "?"),
                "reason": r.get("reason"),
                "calls": decode_execution(r.get("traces") or [], labels, sels, topics, errors, contract),
            }
    missing = [n for n in names if n not in found]
    return [found[n] for n in names if n in found] + [
        {"test": key[n], "status": "error", "error": "forge ran but didn't report this test", "calls": []}
        for n in missing
    ]


def decode_execution(traces, labels, sels, topics, errors, test_contract) -> list[dict]:
    """The Execution phase's call tree as a flat, depth-tagged list.

    Names, most trusted first: vm.label; the contract whose compiled bytecode
    deployed the address (CREATE in any phase); the test contract itself; the only
    deployable contract with the called selector; else a short address.

    Proxies: a DELEGATECALL from the called address with the same selector as the
    call is the proxy forwarding to its implementation. It's folded into the call,
    and the proxy is drawn as '<Implementation> (via proxy)'."""
    arena = None
    for phase, body in traces:
        if phase == "Execution":
            arena = body.get("arena") or []
    if not arena:
        return []
    root_addr = arena[0]["trace"]["address"].lower()
    names: dict[str, str] = created_names(traces, CTX["codes"])
    contracts = set(names)  # addresses with deployed code in this test
    names[root_addr] = test_contract
    names.update(labels)
    concrete = CTX["deployable"]

    def who(addr: str, selector: str = "") -> str:
        addr = addr.lower()
        if addr in names:
            return names[addr]
        owners = {m.split("@")[0] for m, _ in sels.get(selector, []) if m in concrete}
        if len(owners) == 1:  # the only deployable contract with this function: a deterministic guess
            return next(iter(owners))
        return addr[:8] + "…" + addr[-4:]

    def forwarded(node: dict):
        """The child DELEGATECALL that forwards this call unchanged (a proxy), or None."""
        t = node["trace"]
        addr, sel = t["address"].lower(), (t.get("data") or "")[:10]
        for c in node.get("children") or []:
            ct = arena[c]["trace"]
            if (
                ct.get("kind") == "DELEGATECALL"
                and ct["caller"].lower() == addr
                and ct["address"].lower() != addr
                and (ct.get("data") or "")[:10] == sel
            ):
                return arena[c]
        return None

    def events_of(node: dict) -> list[str]:
        out = []
        for log in node.get("logs") or []:
            topics0 = (log.get("raw_log") or {}).get("topics") or []
            if topics0:
                out.append(topics.get(topics0[0], topics0[0][:10]))
        return out

    calls: list[dict] = []

    def walk(idx: int, depth: int, sender: str = "") -> None:
        """<sender>: the pranked address this call is made as ('' = the real caller)."""
        node = arena[idx]
        t = node["trace"]
        addr = t["address"].lower()
        if addr in (CHEATCODES, CONSOLE) or depth > MAX_DEPTH or len(calls) >= MAX_CALLS:
            return
        kind = t.get("kind", "CALL")
        data = t.get("data") or "0x"
        selector = data[:10] if len(data) >= 10 else ""
        children = list(node.get("children") or [])
        events = events_of(node)
        fwd = None if kind.startswith("CREATE") else forwarded(node)
        if fwd is not None:
            impl = fwd["trace"]["address"].lower()
            if addr not in labels:
                names[addr] = f"{who(impl, selector)} (via proxy)"
            children = [c for c in children if arena[c] is not fwd] + list(fwd.get("children") or [])
            events += events_of(fwd)
        callee = who(addr, selector)
        if kind.startswith("CREATE"):
            fn = "new"
        else:
            sigs = sorted({s for _, s in sels.get(selector, [])})
            fn = sigs[0] if len(sigs) == 1 else (selector or "fallback/receive")
        error = ""
        if not t.get("success", True):
            output = t.get("output") or "0x"
            error = errors.get(output[:10], output[:10] or "revert")
        if depth > 0:
            calls.append(
                {
                    "depth": depth,
                    # A prank as a contract is still a distinct actor, not that contract's lifeline.
                    "from": (f"{who(sender)} (pranked)" if sender in contracts else who(sender))
                    if sender
                    else who(t["caller"]),
                    "actor": bool(sender),  # a pranked sender: drawn as an actor
                    "to": callee,
                    "fn": fn,
                    "kind": kind,
                    "ok": bool(t.get("success", True)),
                    "events": events,
                    "error": error,
                }
            )
        # Replay this frame's prank cheatcodes in order: they set the sender of the
        # calls this frame makes next (prank: the next one; startPrank: until stopPrank).
        once, persistent = "", ""
        for child in children:
            ct = arena[child]["trace"]
            if ct["address"].lower() == CHEATCODES:
                cdata = (ct.get("data") or "").lower()
                op = PRANK_OPS.get(cdata[:10])
                if op == "stop":
                    once = persistent = ""
                elif op and len(cdata) >= 10 + 64:
                    who_ = "0x" + cdata[10 + 24 : 10 + 64]
                    if op == "once":
                        once = who_
                    else:
                        persistent = who_
                continue
            walk(child, depth + 1, once or persistent)
            once = ""

    walk(0, 0)
    return calls


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "model":
        model = extract_model(os.path.abspath(argv[1]))
    elif len(argv) == 5 and argv[0] == "traces":
        with open(argv[2]) as f:
            model = json.load(f)
        with open(argv[3]) as f:
            wanted = json.load(f)
        model = run_traces(os.path.abspath(argv[1]), model, wanted)  # type: ignore[assignment]
    else:
        print(__doc__, file=sys.stderr)
        return 2
    out = argv[-1]
    with open(out + ".tmp", "w") as f:
        json.dump(model, f, indent=1, sort_keys=True)
    os.replace(out + ".tmp", out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

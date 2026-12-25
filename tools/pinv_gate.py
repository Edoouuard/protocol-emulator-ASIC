#!/usr/bin/env python3
"""
pinv_gate: no program is released without every proof and enough people.
SPDX-License-Identifier: Apache-2.0

    pinv_gate.py statement IMAGE --policy P (--spec NAME[:K=INT,...] | --no-spec)
        prints the text that people sign: fingerprints of the image, the policy
        and the specification. Each approver reads the policy and the
        specification, then signs it with their own SSH key:
            pinv_gate.py statement ... > request.txt
            ssh-keygen -Y sign -f ~/.ssh/id_ed25519 -n pinv-load request.txt

    pinv_gate.py release IMAGE --policy P (--spec S | --no-spec) --signers FILE
                 --sig request.txt.sig ... [--need 2] --out approved.bin
        1. the timing is proven            (pinv_check)
        2. the function is proven          (pinv_prove), unless --no-spec
        3. the policy is proven            (pinv_guard)
        4. at least --need different keys of FILE signed this very statement
        Only then are the bytes that were checked written to --out.

FILE has one "name keytype key" per line (the plain form of an OpenSSH
allowed_signers file). It belongs to the evaluator: never take it from the
author of the program. One key counts once, whatever the names.
Any doubt or error is a refusal. Exit code: 0 = released, 1 = refused.
"""
import argparse
import hashlib
import pathlib
import re
import subprocess
import sys
import tempfile

import pinv_guard
import pinv_prove
from pinv_prove import Refused

NAMESPACE = "pinv-load"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def parse_spec(text):
    name, _, params = text.partition(":")
    if not re.fullmatch(r"\w+", name):
        raise Refused("bad specification name")
    try:
        return name, {k: int(v, 0) for k, v in (x.split("=") for x in params.split(",") if x)}
    except ValueError:
        raise Refused("specification parameters are NAME=INT,...")


def statement(image, policy, spec):
    lines = ["PinV: approval to load one program", f"image sha256 {sha(image)} ({len(image)} bytes)",
             f"policy sha256 {sha(policy)}"]
    if spec:
        name, params = parse_spec(spec)
        f = pinv_prove.HERE.parent / "specs" / f"{name}.py"
        if not f.exists():
            raise Refused(f"no specification {name}")
        args = "".join(f" {k}={v}" for k, v in sorted(params.items()))
        lines.append(f"function {name}{args}, specification sha256 {sha(f.read_bytes())}")
    else:
        lines.append("function NOT PROVEN: timing and policy only")
    return ("\n".join(lines) + "\n").encode()


def read_signers(text):
    signers = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        f = line.split()
        if len(f) < 3 or not re.fullmatch(r"[\w.@+-]+", f[0]) or not re.fullmatch(r"(sk-)?(ssh|ecdsa)-[\w@.-]+", f[1]):
            raise Refused(f"signers: cannot read {line[:40]!r}")
        if f[2] in signers:
            raise Refused(f"signers: {f[0]} and {signers[f[2]][0]} have the same key")
        signers[f[2]] = f[0], f[1]
    return signers


def who_signed(message, signers, signatures):
    """Names of the signers with a valid signature. One key counts once."""
    found = {}
    with tempfile.TemporaryDirectory() as t:
        for key, (name, kind) in signers.items():
            one = pathlib.Path(t) / "one"
            one.write_text(f"{name} {kind} {key}\n")
            for s in signatures:
                r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(one), "-I", name, "-n", NAMESPACE,
                                    "-s", str(s)], input=message, capture_output=True)
                if r.returncode == 0:
                    found[key] = name
    return sorted(found.values())


def release(image, policy, spec, signers, signatures, need, say=print):
    """Raises Refused unless everything holds."""
    if need < 1:
        raise Refused("at least one approval is needed")
    message = statement(image, policy, spec)
    names = who_signed(message, read_signers(signers), signatures)
    if len(names) < need:
        raise Refused(f"{len(names)} valid approval(s) of this exact program, policy and specification, {need} needed")
    say(f"  approved by {', '.join(names)}")
    if spec:
        name, params = parse_spec(spec)
        mod = pinv_prove.load_spec(name)
        if sha(mod.source).encode() not in message:
            raise Refused("the specification changed after the approvals were checked")
        pinv_prove.prove(image, mod, params, say=say)
    else:
        pinv_prove.prove_timing(image)
        say("  timing proven; function NOT proven, and the approvers signed that")
    n, used = pinv_guard.guard(image, policy.decode())
    say(f"  policy: proven; pins it can write: {pinv_guard.pins(used)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("statement", "release"):
        p = sub.add_parser(cmd)
        p.add_argument("image")
        p.add_argument("--policy", required=True)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--spec")
        g.add_argument("--no-spec", action="store_true")
        if cmd == "release":
            p.add_argument("--signers", required=True)
            p.add_argument("--sig", action="append", default=[])
            p.add_argument("--need", type=int, default=2)
            p.add_argument("--out", required=True)
    a = ap.parse_args()
    try:
        image, policy = pathlib.Path(a.image).read_bytes(), pathlib.Path(a.policy).read_bytes()
        if a.cmd == "statement":
            sys.stdout.write(statement(image, policy, a.spec).decode())
            return
        release(image, policy, a.spec, pathlib.Path(a.signers).read_text(), a.sig, a.need)
        pathlib.Path(a.out).write_bytes(image)
    except Exception as e:                      # fail closed: an error is a refusal
        print(f"REFUSED: {e}" if isinstance(e, Refused) else f"REFUSED: {type(e).__name__}: {e}")
        sys.exit(1)
    print(f"RELEASED: {a.out}, sha256 {sha(image)}")


if __name__ == "__main__":
    main()

"""The three registries (owner, products, agents) and the owner's rules, loaded and checked.

Registry files in registry/ are the source of truth. An entry that fails its schema, or a product
claim whose evidence file does not exist, is never handed to an agent: load() reports it and leaves
it out. Adding a product, a rule or an agent is a new or changed entry here, not new code.

    python -m kestrel.registry            # check every entry
    python -m kestrel.registry --render   # also write OFFER.md and RULES.md from the entries
"""

from __future__ import annotations

import copy
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
REG = ROOT / "registry"


def _load_yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _schema(name: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads((REG / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8")))


def _merge(base: dict, over: dict) -> dict:
    """An instance inherits from its base and changes only what differs. Dicts merge; lists and values replace."""
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def evidence_root(product: dict) -> Path:
    eb = product["evidence_base"]
    return (ROOT / os.environ.get(eb["local_env"], eb["local_default"])).resolve()


@dataclass
class Registry:
    owner: dict
    products: dict[str, dict]
    agents: dict[str, dict]
    rules: dict
    errors: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)

    def rule(self, rid: str) -> dict:
        return next(r for r in self.rules["rules"] if r["id"] == rid)

    def product(self, pid: str) -> dict:
        return self.products[pid]

    def claim(self, product_id: str, claim_id: str) -> dict | None:
        return next((c for c in self.products[product_id]["claims"] if c["id"] == claim_id), None)

    def template(self, product_id: str, purpose: str) -> dict | None:
        ts = [t for t in self.products[product_id]["templates"] if t["purpose"] == purpose and t["approved"]]
        return max(ts, key=lambda t: t["version"]) if ts else None


def load(check_evidence: bool = True) -> Registry:
    errors: list[str] = []
    versions: dict[str, str] = {}

    owner = _load_yaml(REG / "owner.yaml")
    errs = [f"owner: {e.message}" for e in _schema("owner").iter_errors(owner)]
    errors += errs
    if errs:
        raise SystemExit("The owner entry fails its schema; nothing can run:\n" + "\n".join(errs))
    versions["owner"] = f"{owner['id']}@v{owner['version']}"

    rules = _load_yaml(REG / "rules.yaml")
    errs = [f"rules: {e.message}" for e in _schema("rules").iter_errors(rules)]
    if errs:
        raise SystemExit("The rules fail their schema; nothing can run:\n" + "\n".join(errs))
    versions["rules"] = f"rules@v{rules['version']}"

    products: dict[str, dict] = {}
    pv = _schema("product")
    for f in sorted((REG / "products").glob("*.yaml")):
        p = _load_yaml(f)
        errs = [f"product {f.name}: {e.message}" for e in pv.iter_errors(p)]
        if not errs and check_evidence:
            root = evidence_root(p)
            for c in p["claims"]:
                for ev in c["evidence"]:
                    if not (root / ev).is_file():
                        errs.append(f"product {p['id']}: claim {c['id']} cites {ev}, which is not in {root}")
            for t in p["templates"]:
                for cid in t.get("claims", []):
                    if not any(c["id"] == cid for c in p["claims"]):
                        errs.append(f"product {p['id']}: template {t['id']} names unknown claim {cid}")
        if errs:
            errors += errs  # the entry is left out: no agent reads a product that fails its checks
            continue
        if p["status"] != "live":
            continue
        products[p["id"]] = p
        versions[f"product:{p['id']}"] = f"{p['id']}@v{p['version']}"

    raw = {(_load_yaml(f))["id"]: _load_yaml(f) for f in sorted((REG / "agents").glob("*.yaml"))}

    def resolved(aid: str, seen=()) -> dict:
        rec = raw[aid]
        if aid in seen:
            raise SystemExit(f"agent {aid}: extends loop")
        parent = rec.get("extends")
        out = _merge(resolved(parent, seen + (aid,)), rec) if parent else copy.deepcopy(rec)
        out["abstract"] = bool(rec.get("abstract"))  # being a base is not inherited
        return out

    av = _schema("agent")
    agents: dict[str, dict] = {}
    for aid in raw:
        rec = resolved(aid)
        errs = [f"agent {aid}: {e.message}" for e in av.iter_errors(rec)]
        if errs:
            errors += errs
            continue
        if rec.get("abstract"):
            continue
        agents[aid] = rec
        versions[f"agent:{aid}"] = f"{aid}@v{rec['version']}"

    return Registry(owner, products, agents, rules, errors, versions)


def money(cents: int, currency: str = "USD") -> str:
    sym = {"USD": "$", "EUR": "€", "GBP": "£"}.get(currency, currency + " ")
    return f"{sym}{cents / 100:,.0f}" if cents % 100 == 0 else f"{sym}{cents / 100:,.2f}"


def render_offer(reg: Registry) -> str:
    out = ["# Offer", "",
           "Generated from `registry/products/*.yaml` by `python -m kestrel.registry --render`. Do not edit by hand:",
           "change the product entry, and this file and every agent change with it.", ""]
    for p in reg.products.values():
        o, base = p["offer"], p["evidence_base"]["repo"].rstrip("/")
        out += [f"## {p['title']} (`{p['id']}` v{p['version']}, {p['status']})", "",
                f"**What it delivers:** {p['delivers']['outcome']}", "",
                f"**For whom:** {p['delivers']['for_whom']}", "",
                f"**Price:** {money(o['price_cents'], o['currency'])} per {o['unit']}."]
        if o.get("pilot"):
            out.append(f"**Pilot:** {o['pilot']['units']} {o['unit']}s for {money(o['pilot']['price_cents'], o['currency'])}; {o['pilot']['terms']}.")
        out.append(f"**Approved discounts:** {', '.join(d['id'] for d in o['approved_discounts']) or 'none'}.")
        ch = p["delivery_channel"]
        out += [f"**Delivered through:** {ch['kind']}" + (f" (`{ch.get('submit')}`, `{ch.get('status')}`)" if ch.get("submit") else "") + ".", "",
                "| Claim | Evidence | Measured |", "|---|---|---|"]
        for c in p["claims"]:
            ev = ", ".join(f"[{e}]({base}/blob/main/{e})" for e in c["evidence"])
            out.append(f"| {c['text']} (`{c['id']}`) | {ev} | {c['measured']} |")
        out += ["", "**What it does not do:**", ""]
        out += [f"- {l['text']} (`{l['id']}`)" for l in p["limits"]]
        out.append("")
    return "\n".join(out)


def render_rules(reg: Registry) -> str:
    out = ["# Rules", "",
           f"The owner's rules (`registry/rules.yaml`, version {reg.rules['version']}), generated by "
           "`python -m kestrel.registry --render`. Tiers: act, act and tell the owner, wait for the owner (approve), never.", "",
           "| # | Rule | Owner | Scope | Tier | Enforced in |", "|---|---|---|---|---|---|"]
    for r in reg.rules["rules"]:
        out.append(f"| {r['id']} | **{r['title']}.** {r['text']} | {r['owner']} | {r['scope']} | {r['tier']} | {r['enforced_in']} |")
    return "\n".join(out) + "\n"


def main() -> None:
    reg = load()
    for k, v in reg.versions.items():
        print(f"ok  {k:28s} {v}")
    for e in reg.errors:
        print(f"ERR {e}")
    if "--render" in sys.argv:
        (ROOT / "OFFER.md").write_text(render_offer(reg), encoding="utf-8")
        (ROOT / "RULES.md").write_text(render_rules(reg), encoding="utf-8")
        print("wrote OFFER.md and RULES.md")
    sys.exit(1 if reg.errors else 0)


if __name__ == "__main__":
    main()

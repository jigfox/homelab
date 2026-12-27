#!/usr/bin/env python3
"""Find fields in the cluster that only the old Pulumi setup still owns and
that git does not declare.

usage: python3 -I pulumi-leftovers.py <repo-root> [--verbose] [--strip]

Server-side apply never removes a field another field manager owns, so a
value Pulumi once set survives every Flux/Helm apply that doesn't mention it
(e.g. a literal env value that shadows envFrom). For every object with a
`pulumi-kubernetes-*` manager this takes the leaf fields owned by Pulumi and
no other manager, then looks each one up in the object as declared in git:

- Helm objects (meta.helm.sh annotations): `helm get manifest` of the
  release. helm-controller patches client-side and only records the fields
  it changed, so ownership alone says nothing there.
- Flux objects (kustomize.toolkit.fluxcd.io labels): `flux build
  kustomization` of the Kustomization from the local checkout (sources other
  than the GitRepository flux-system are skipped).
- Anything else is reported as unmanaged as a whole.

A field present in the declared object is fine (only stale ownership). A
missing one is a leftover. The report lists paths, never values. Exit code 1
if anything is found. Read-only, except with --strip: that removes the Pulumi
entries from the managedFields of every object found clean (the fields stay,
only their stale owner goes); objects with leftovers or skipped ones keep
theirs.
"""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

PULUMI = "pulumi-kubernetes-"
SKIP_RESOURCES = {"events", "events.events.k8s.io"}
# metadata Pulumi wrote about itself; irrelevant for the workload
IGNORED_PREFIXES = (
    ("f:metadata", "f:annotations", "f:pulumi.com/autonamed"),
    ("f:metadata", "f:annotations", "f:pulumi.com/patchForce"),
    ("f:metadata", "f:labels", "f:app.kubernetes.io/managed-by"),
)
# fields Pulumi sent explicitly that the API server defaults to the same value
# anyway, so git leaving them out changes nothing: (kind, path) -> value
API_DEFAULTS = {
    ("Secret", ("f:type",)): "Opaque",
}


def run(*cmd, cwd=None):
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()}")
    return r.stdout


def docs(yaml_text):
    """Multi-doc YAML -> list of dicts (through yq, no PyYAML in stdlib)."""
    out = subprocess.run(["yq", "-o", "json", "-I0", "."], input=yaml_text,
                         capture_output=True, text=True, check=True).stdout
    return [d for d in (json.loads(line) for line in out.splitlines() if line.strip())
            if isinstance(d, dict) and d.get("kind")]


def leaves(tree, prefix=()):
    """Paths of the owned leaf fields in a managedFields fieldsV1 tree."""
    for key, sub in tree.items():
        if key == ".":
            continue
        path = prefix + (key,)
        if sub:
            yield from leaves(sub, path)
        else:
            yield path


def step(node, seg):
    """Follow one fieldsV1 path segment; None if it does not exist."""
    kind, _, rest = seg.partition(":")
    if kind == "f":
        return node.get(rest) if isinstance(node, dict) else None
    if not isinstance(node, list):
        return None
    if kind == "i":
        i = int(rest)
        return node[i] if i < len(node) else None
    if kind == "v":
        want = json.loads(rest)
        return want if want in node else None
    if kind == "k":
        want = json.loads(rest)
        for item in node:
            if not isinstance(item, dict):
                continue
            # protocol is defaulted by the API server and often omitted in git
            if all(item.get(k, "TCP" if k == "protocol" else None) == v for k, v in want.items()):
                return item
    return None


def value_at(obj, path):
    node = obj
    for seg in path:
        node = step(node, seg)
        if node is None:
            return None
    return node


def missing_at(obj, path):
    """Index of the first path segment that does not exist in obj, or None."""
    node = obj
    for i, seg in enumerate(path):
        node = step(node, seg)
        if node is None:
            return i
    return None


def pretty(path):
    out = ""
    for seg in path:
        kind, _, rest = seg.partition(":")
        if kind == "f":
            out += ("." if out else "") + rest
        elif kind == "k":
            out += "[" + ",".join(f"{k}={v}" for k, v in json.loads(rest).items()) + "]"
        elif kind == "v":
            out += f"[={rest}]"
        else:
            out += f"[{rest}]"
    return out


def list_resource(res):
    try:
        data = json.loads(run("kubectl", "get", res, "-A", "-o", "json", "--show-managed-fields"))
    except RuntimeError:
        return []
    return [(res, o) for o in data.get("items", [])
            if any(m.get("manager", "").startswith(PULUMI) for m in o["metadata"].get("managedFields") or [])]


def pulumi_only(obj):
    mine, other = set(), set()
    for m in obj["metadata"].get("managedFields") or []:
        target = mine if m.get("manager", "").startswith(PULUMI) else other
        target.update(leaves(m.get("fieldsV1") or {}))
    other_prefixes = {p[:i] for p in other for i in range(1, len(p) + 1)}
    return sorted(p for p in mine - other
                  if not any(p[:i] in other for i in range(1, len(p)))
                  and p not in other_prefixes
                  and not any(p[:len(x)] == x for x in IGNORED_PREFIXES))


class Desired:
    def __init__(self, root):
        self.root = root
        self.cache = {}

    def _helm(self, ns, rel):
        return docs(run("helm", "-n", ns, "get", "manifest", rel))

    def _flux(self, ns, name):
        ks = json.loads(run("kubectl", "-n", ns, "get", "kustomization", name, "-o", "json"))
        src = ks["spec"]["sourceRef"]
        if (src.get("kind"), src.get("name")) != ("GitRepository", "flux-system"):
            raise LookupError(f"source {src.get('kind')}/{src.get('name')} is not this repo")
        path = os.path.join(self.root, ks["spec"].get("path", "./"))
        return docs(run("flux", "build", "kustomization", name, "-n", ns, "--path", path, cwd=self.root))

    def objects(self, obj):
        md = obj["metadata"]
        ann, lab = md.get("annotations") or {}, md.get("labels") or {}
        if "meta.helm.sh/release-name" in ann:
            key = ("helm", ann.get("meta.helm.sh/release-namespace", ""), ann["meta.helm.sh/release-name"])
        elif "kustomize.toolkit.fluxcd.io/name" in lab:
            key = ("flux", lab.get("kustomize.toolkit.fluxcd.io/namespace", "flux-system"),
                   lab["kustomize.toolkit.fluxcd.io/name"])
        else:
            return None, None
        if key not in self.cache:
            try:
                self.cache[key] = (self._helm if key[0] == "helm" else self._flux)(key[1], key[2])
            except (RuntimeError, LookupError) as e:
                self.cache[key] = e
        return key, self.cache[key]


def find(manifests, obj):
    md = obj["metadata"]
    for d in manifests:
        dmd = d.get("metadata") or {}
        if d.get("kind") == obj["kind"] and dmd.get("name") == md["name"] \
                and dmd.get("namespace", md.get("namespace")) == md.get("namespace"):
            return d
    return None


def strip_pulumi(res, obj):
    """Remove the Pulumi entries from managedFields. The fields themselves
    stay; only their stale ownership goes. Each removal is guarded by a test
    of the manager name, so a concurrent change of the list fails the patch
    instead of removing the wrong entry."""
    md = obj["metadata"]
    mf = md.get("managedFields") or []
    idx = [i for i, m in enumerate(mf) if m.get("manager", "").startswith(PULUMI)]
    if len(idx) == len(mf):  # an empty list would be ignored by the API server
        print(f"{obj['kind']} {md.get('namespace', '-')}/{md['name']}: only Pulumi owns it, not stripped",
              file=sys.stderr)
        return False
    ops = []
    for i in reversed(idx):
        ops.append({"op": "test", "path": f"/metadata/managedFields/{i}/manager", "value": mf[i]["manager"]})
        ops.append({"op": "remove", "path": f"/metadata/managedFields/{i}"})
    cmd = ["kubectl", "patch", res, md["name"], "--type", "json", "-p", json.dumps(ops)]
    if md.get("namespace"):
        cmd += ["-n", md["namespace"]]
    try:
        run(*cmd)
        return True
    except RuntimeError as e:
        print(f"{obj['kind']} {md.get('namespace', '-')}/{md['name']}: {e}", file=sys.stderr)
        return False


def main():
    root = sys.argv[1]
    verbose = "--verbose" in sys.argv[2:]
    strip = "--strip" in sys.argv[2:]
    resources = [r for r in run("kubectl", "api-resources", "--verbs=list", "-o", "name").split()
                 if r not in SKIP_RESOURCES]
    with ThreadPoolExecutor(16) as pool:
        objs = [x for batch in pool.map(list_resource, resources) for x in batch]

    desired = Desired(root)
    findings, notes, clean = [], [], []
    for res, obj in sorted(objs, key=lambda x: (x[1]["kind"], x[1]["metadata"].get("namespace", ""),
                                                x[1]["metadata"]["name"])):
        md = obj["metadata"]
        ident = f"{obj['kind']} {md.get('namespace', '-')}/{md['name']}"
        # managedFields can outlive the field itself (e.g. a Service changed
        # from LoadBalancer to ClusterIP drops allocateLoadBalancerNodePorts)
        paths = [p for p in pulumi_only(obj)
                 if (live := value_at(obj, p)) is not None
                 and API_DEFAULTS.get((obj["kind"], p), object()) != live]
        if not paths:
            clean.append((res, obj))
            continue
        key, manifests = desired.objects(obj)
        if key is None:
            findings.append((ident, "not managed by Flux or Helm: adopt it into git or delete it", []))
            continue
        owner = f"{key[0]} {key[1]}/{key[2]}"
        if isinstance(manifests, Exception):
            notes.append(f"{ident} ({owner}): skipped, {manifests}")
            continue
        want = find(manifests, obj)
        if want is None:
            # e.g. a CRD from Helm's crds/ directory, which is not part of the
            # release manifest: nothing to compare with, so never stripped
            notes.append(f"{ident} ({owner}): not in the rendered manifests, skipped")
            continue
        extra = set()
        for p in paths:
            i = missing_at(want, p)
            if i is not None:
                extra.add(p[: i + 1])
        if extra:
            findings.append((ident, owner, sorted(pretty(p) for p in extra)))
        else:
            clean.append((res, obj))

    for ident, why, fields in findings:
        print(f"{ident}  [{why}]")
        for f in fields:
            print(f"  {f}")
    if verbose:
        for n in notes:
            print(f"note: {n}", file=sys.stderr)
    if strip:
        failed = [x for x in clean if not strip_pulumi(*x)]
        print(f"\nstripped the Pulumi managedFields entries of {len(clean) - len(failed)} clean objects"
              + (f", {len(failed)} failed" if failed else ""), file=sys.stderr)
    print(f"\n{len(objs)} objects with a Pulumi field manager: {len(findings)} with leftovers, "
          f"{len(clean)} clean, {len(notes)} skipped" + ("" if verbose or not notes else " (--verbose lists them)"),
          file=sys.stderr)
    sys.exit(1 if findings else 0)


if __name__ == "__main__":
    main()

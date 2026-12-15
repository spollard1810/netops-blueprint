"""Supplement Kubeconform with Kubernetes' own CRD schema and the rendered operator contracts."""

import hashlib
import json
import sys
from pathlib import Path

import requests
import yaml
from jsonschema import Draft7Validator

URL = "https://raw.githubusercontent.com/kubernetes/kubernetes/f28b4c9efbca5c5c0af716d9f2d5702667ee8a45/api/openapi-spec/v3/apis__apiextensions.k8s.io__v1_openapi.json"
SHA = "e67d9d38b1cd5d7e74181275586105f58c5ac0d364f619dfe1dd2d63f11a2eb4"


def main(directory):
    raw = requests.get(URL, timeout=30)
    raw.raise_for_status()
    if hashlib.sha256(raw.content).hexdigest() != SHA:
        raise ValueError("Kubernetes schema checksum mismatch")
    spec = json.loads(raw.content)
    spec["$ref"] = (
        "#/components/schemas/io.k8s.apiextensions-apiserver.pkg.apis.apiextensions.v1.CustomResourceDefinition"
    )
    validator = Draft7Validator(spec)
    contracts = {}
    resources = []
    count = 0
    for path in directory.glob("*.yaml"):
        with path.open(encoding="utf-8") as stream:
            for obj in yaml.load_all(stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
                if not obj:
                    continue
                if obj["kind"] == "CustomResourceDefinition":
                    validator.validate(obj)
                    count += 1
                    crd = obj["spec"]
                    for version in crd["versions"]:
                        if version["served"]:
                            key = (crd["group"] + "/" + version["name"], crd["names"]["kind"])
                            contracts[key] = Draft7Validator(version["schema"]["openAPIV3Schema"])
                elif obj["kind"] in ("Application", "AppProject", "AWX"):
                    resources.append(obj)
    for obj in resources:
        contracts[obj["apiVersion"], obj["kind"]].validate(obj)
    if {r["kind"] for r in resources} != {"Application", "AppProject", "AWX"}:
        raise ValueError("missing custom resources")
    print(f"Validated {count} CRDs and {len(resources)} custom resources")


if __name__ == "__main__":
    main(Path(sys.argv[1]))

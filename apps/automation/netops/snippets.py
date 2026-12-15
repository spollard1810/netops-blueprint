import json
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

from jinja2 import StrictUndefined
from jinja2.sandbox import ImmutableSandboxedEnvironment
from jsonschema import Draft202012Validator, FormatChecker

from netops_inventory.model import Device, identifier, load


def render(root: Path, device: Device, recipe: Path) -> str:
    steps = load(recipe)
    if not isinstance(steps, list) or not steps:
        raise ValueError("recipe must contain ordered steps")
    results = []
    for step in steps:
        if set(step) != {"snippet", "inputs"}:
            raise ValueError("each step needs snippet and inputs")
        directory = root / identifier(step["snippet"])
        schema = load(directory / "schema.yml")
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(step["inputs"])
        source = (directory / (device.platform + ".j2")).read_text(encoding="utf-8")
        engine = ImmutableSandboxedEnvironment(
            undefined=StrictUndefined, autoescape=device.platform == "panos"
        )
        text = engine.from_string(source).render(device=asdict(device), inputs=step["inputs"]).strip()
        if not text:
            raise ValueError("empty rendered snippet")
        if device.platform == "panos":
            ET.fromstring(text)
        if device.platform == "ion":
            results.append(json.loads(text))
        else:
            results.append(text)
    if device.platform == "ion":
        return json.dumps(results, indent=2, sort_keys=True)
    return "\n".join(results)

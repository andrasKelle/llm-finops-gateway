from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
CHART = ROOT / "deploy" / "helm" / "llm-finops-gateway" / "Chart.yaml"


def test_chart_app_version_follows_the_package_version() -> None:
    # a release bumps pyproject.toml; the chart's appVersion picks the default image tag
    # (v<appVersion>), so it must not stay behind
    chart = yaml.safe_load(CHART.read_text())
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert chart["appVersion"] == pyproject["project"]["version"]

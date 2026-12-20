# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import pathlib

PROJECT_ROOT = pathlib.Path(__file__).parents[3]


def test_element_workflow_builds_and_optionally_publishes_one_element():
    workflow = (PROJECT_ROOT / ".github/workflows/exordos-element.yml").read_text()

    assert workflow.count('"${EXORDOS_BIN}" build .') == 1
    assert workflow.count('"${EXORDOS_BIN}" push .') == 1
    assert "PUBLISH_REQUESTED" in workflow
    assert "profile:" not in workflow
    assert "production_migration" not in workflow
    assert "manifest-var" not in workflow
    assert "workspace-mail" not in workflow
    assert "prepare-workspace-ui-source.sh" not in workflow
    assert "WORKSPACE_UI_REPOSITORY" not in workflow


def test_element_packages_only_the_backend_source():
    build_config = (PROJECT_ROOT / "exordos/exordos.yaml").read_text()
    install = (PROJECT_ROOT / "exordos/images/backend-install.sh").read_text()

    assert "workspace-ui" not in build_config
    assert "workspace-ui" not in install
    assert "node-toolchain" not in install


def test_mobile_push_manifest_uses_the_element_repository_path():
    build_config = (PROJECT_ROOT / "exordos/exordos.yaml").read_text()

    for mode in ("direct", "mesh"):
        manifest = f"manifests/workspace_{mode}_firebase_push.yaml.j2"
        assert f"manifest: {manifest}" in build_config
        assert (PROJECT_ROOT / "exordos" / manifest).exists()
    assert "manifest: manifests/workspace_mobile_push.yaml.j2" not in build_config


def test_repository_has_no_python_package_publication_workflow():
    workflows = PROJECT_ROOT / ".github/workflows"

    assert not (workflows / "publish-to-pypi.yml").exists()
    assert not any("pypi" in path.name.lower() for path in workflows.iterdir())


def test_backend_workers_can_import_uuid_loader_from_private_checkout():
    install = (PROJECT_ROOT / "exordos/images/backend-install.sh").read_text()
    assert 'sudo chmod a+x "$GC_PATH"' in install
    assert 'sudo -u nobody "$VENV_PATH/bin/python"' in install
    assert "get_loader(2950" in install

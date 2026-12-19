# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License.

import pytest

import workspace.messenger_api.dm.v2_models as v2_models
from workspace.messenger_api.dm import models


@pytest.mark.parametrize(
    "model",
    (
        v2_models.WorkspaceStream,
        v2_models.WorkspaceStreamBinding,
        v2_models.WorkspaceStreamTopic,
        v2_models.WorkspaceUserTopicBinding,
        v2_models.WorkspaceMessage,
        v2_models.WorkspaceMessageReactionFact,
        models.WorkspaceFile,
    ),
)
def test_domain_entities_do_not_have_sync_state(model):
    assert not {
        "source_name",
        "provider_identity",
        "provider_uuid",
        "status",
    }.intersection(model.properties.properties)

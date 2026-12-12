"""Launch configuration and scoped ownership shared by the CLI and SDK transports."""
from __future__ import annotations

import os
from pathlib import Path

from .dsh_environment import runtime_directories, share_scoped_patch
from .dsh_types import DshUnavailable


class DshHarnessConfig:
    """Shared launch configuration and per-owner evidence scopes for both transports."""

    @classmethod
    def _from_environment_paths(cls):
        cli = os.environ.get("FORGEFLOW_DSH_CLI", "").strip()
        patch = os.environ.get("FORGEFLOW_DSH_PATCH", "").strip()
        if not cli or not patch:
            return None

        home, workspace = runtime_directories(os.environ)
        return cls(
            cli=Path(cli), patch=Path(patch),
            home=home, workspace=workspace,
            node=os.environ.get("FORGEFLOW_DSH_NODE", "node"),
            model=os.environ.get("FORGEFLOW_DSH_MODEL", "deepseek-flash"),
            reasoning_effort=os.environ.get("FORGEFLOW_DSH_REASONING_EFFORT"),
        )

    def with_evidence(self, evidence: Path):
        from .dsh_permissions import scoped_image_root, scoped_patch
        image_root = scoped_image_root(self.workspace, evidence)
        try:
            patch = scoped_patch(self.patch, evidence, image_root=image_root,
                image_tool_module=self.cli.parent.parent.parent / "dsh-tool-fs/lib/index.js",
                reasoning_effort=self.reasoning_effort)
            share_scoped_patch(patch)
        except (OSError, ValueError):
            raise DshUnavailable("dsh_permissions_unavailable") from None
        scoped = type(self)(
            cli=self.cli, patch=patch, home=self.home, workspace=self.workspace,
            node=self.node, model=self.model, timeout=self.timeout,
            sessions_file=evidence.with_suffix(".sessions.json"),
            knowledge_root=self.knowledge_root,
            reasoning_effort=self.reasoning_effort,
        )
        scoped.evidence_path = evidence
        scoped.image_root = image_root
        scoped._composition_source = self.patch
        return scoped

    def with_model(self, settings):
        from .dsh_permissions import bind_model_harness

        return bind_model_harness(self, settings)

    def close(self) -> None:
        from .dsh_permissions import close_model_harness

        close_model_harness(self)

    def configured(self) -> bool:
        return self.cli.is_file() and self.patch.is_file() and self.workspace.is_dir()

import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from django.urls import reverse

from teatree.dash.skill_control import SkillDashboardSource, build_skill_dashboard
from teatree.dash.views.skills import DashboardState
from teatree.harness_skills import SkillsHarness
from teatree.provisioning.declared import DeclaredDependency
from teatree.provisioning.skill_provenance import (
    ImageBuild,
    SkillInstallationFact,
    SkillInstallKind,
    SkillProvenanceProbe,
)
from teatree.provisioning.skills_cli import (
    SKILLS_CLI_VERSION,
    SKILLS_RECEIPT_VERSION,
    HarnessSkillInventory,
    InstalledSkill,
    SkillsInventoryReceipt,
)
from teatree.provisioning.skills_receipt import write_inventory_receipt
from teatree.skill_support.demands import SkillDemand
from teatree.skill_support.inventory import EmbeddedSkillClosure, SkillDeclaration, SkillIdentity, SkillInventory
from tests._git_repo import make_git_repo
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase


def _installed_skill(inventory: str, front_door: Path) -> str:
    [row] = [row for row in re.findall(r"<li .*?</li>", inventory, re.DOTALL) if str(front_door) in row]
    return row


def _state(tmp_path: Path) -> DashboardState:
    code = SkillIdentity("t3", "code")
    inventory = SkillInventory(
        declarations=(SkillDeclaration(code, tmp_path / "code" / "SKILL.md", (), (), ()),),
        missing_references=(),
        cycles=(),
        agent_closures=(EmbeddedSkillClosure("coder", (code,), (), (code,), ()),),
        phase_closures=(EmbeddedSkillClosure("coding", (code,), (), (code,), ()),),
    )
    collision = InstalledSkill(
        "Code",
        "/manager/Code",
        "global",
        ("Claude Code",),
        "acme/skills",
        "https://example.invalid/acme/skills.git",
        "github",
        SkillInstallationFact("/home/.claude/skills/Code", SkillInstallKind.COPY, None, None),
    )
    required = InstalledSkill(
        "writing-plans",
        "/manager/writing-plans",
        "global",
        ("Claude Code",),
        "vendor/methodology",
        "https://example.invalid/vendor/methodology.git",
        "github",
        SkillInstallationFact("/home/.claude/skills/writing-plans", SkillInstallKind.SYMLINK, "/src/methodology", None),
    )
    optional = InstalledSkill(
        "optional",
        "/manager/optional",
        "global",
        ("Claude Code",),
        "acme/skills",
        None,
        "github",
        SkillInstallationFact("/home/.claude/skills/optional", SkillInstallKind.COPY, None, None),
    )
    receipt = SkillsInventoryReceipt(
        SKILLS_RECEIPT_VERSION,
        datetime(2026, 9, 22, 8, 0, tzinfo=UTC),
        SKILLS_CLI_VERSION,
        (HarnessSkillInventory(SkillsHarness.CLAUDE_CODE, (collision, required, optional)),),
    )
    dependencies = (
        DeclaredDependency("skill", "writing-plans", "apm.yml", "install", "vendor/methodology/writing-plans#abc"),
    )
    demands = (SkillDemand("review_skill", "review"),)
    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(inventory, dependencies, demands),
        receipt=receipt,
        receipt_error=None,
        now=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
    )
    return DashboardState(dashboard, inventory, dependencies, demands)


class SkillsPageTestCase(TestCase):
    def test_collision_rows_are_marked_for_attention_and_say_what_they_collide_with(self) -> None:
        with patch("teatree.dash.views.skills._load_state", return_value=_state(Path("/tmp/skills-page"))):
            html = self.client.get(reverse("dash:skills")).content.decode()

        assert "data-ui-attention" in html
        assert any(word.startswith("Same name as") and tone == "danger" for word, _v, tone, _t in badges(html))

    def test_get_is_cached_only_and_renders_accessible_collision_and_dependency_detail(self) -> None:
        state = _state(Path("/tmp/skills-page"))
        with (
            patch("teatree.dash.views.skills._load_state", return_value=state),
            patch("teatree.dash.views.skills.refresh_inventory_receipt", side_effect=AssertionError("GET refreshed")),
        ):
            response = self.client.get(reverse("dash:skills"))

        assert response.status_code == 200
        html = response.content.decode()
        assert re.search(r"<h1>\d+ skills guide the agents</h1>", html)
        assert 'ac-count-badge">1<' in html
        assert '<div class="stat-title">Same name twice</div><div class="stat-value">1</div>' in html
        assert (
            html.count('data-component="skill_row" data-object="skill" data-variant="teatree" data-ui-attention')
            + html.count('data-component="skill_row" data-object="skill" data-variant="harness" data-ui-attention')
            == 2
        )
        assert "t3:code" in html
        assert "acme/skills:Code" in html
        assert "/tmp/skills-page/code/SKILL.md" in html
        assert "coder" in html
        assert "coding" in html
        assert "writing-plans" in html
        assert "apm.yml" in html
        assert "Look again" in html
        of_teatree = html.split('id="teatree-skills"', 1)[1].split('id="required-skills"', 1)[0]
        assert "<button" not in of_teatree

    def test_get_filters_server_side_without_hiding_the_nav_collision_badge(self) -> None:
        state = _state(Path("/tmp/skills-page"))
        with patch("teatree.dash.views.skills._load_state", return_value=state):
            response = self.client.get(reverse("dash:skills"), {"q": "optional"})

        html = response.content.decode()
        assert response.status_code == 200
        assert "acme/skills:optional" in html
        assert "acme/skills:Code" not in html
        assert 'ac-count-badge">1<' in html

    def test_missing_and_malformed_receipts_render_stale_page_without_subprocess(self) -> None:
        paths = [Path("/tmp/absent-skills-receipt.json"), Path("/tmp/malformed-skills-receipt.json")]
        paths[0].unlink(missing_ok=True)
        paths[1].write_text("not-json")
        self.addCleanup(paths[1].unlink, missing_ok=True)

        for path in paths:
            with (
                self.subTest(path=str(path)),
                patch("teatree.dash.views.skills._receipt_path", return_value=path),
                patch("teatree.dash.views.skills.SkillInventory.load", return_value=SkillInventory((), (), (), (), ())),
                patch("teatree.dash.views.skills.skills_declared_in_apm_manifest", return_value=[]),
                patch("teatree.dash.views.skills.skill_demands_by_overlay", return_value={}),
                patch("teatree.provisioning.skills_cli._run_command", side_effect=AssertionError("GET ran CLI")),
                patch("teatree.provisioning.skill_provenance._run_command", side_effect=AssertionError("GET ran git")),
            ):
                response = self.client.get(reverse("dash:skills"))

            assert response.status_code == 200
            assert b"Stale" in response.content
            assert b"Look again" in response.content or b"invalid" in response.content.lower()

    def test_a_skill_linked_into_a_plain_shared_folder_reads_not_a_linked_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            shared = root / "agents-home" / "skills" / "e2e-review"
            shared.mkdir(parents=True)
            front_door = root / ".claude" / "skills" / "e2e-review"
            front_door.parent.mkdir(parents=True)
            front_door.symlink_to(shared, target_is_directory=True)
            linked = InstalledSkill(
                "e2e-review",
                str(shared),
                "global",
                ("Claude Code",),
                None,
                None,
                None,
                SkillProvenanceProbe().probe(front_door),
            )
            receipt_path = root / "inventory.json"
            write_inventory_receipt(
                receipt_path,
                SkillsInventoryReceipt(
                    SKILLS_RECEIPT_VERSION,
                    datetime.now(UTC),
                    SKILLS_CLI_VERSION,
                    (HarnessSkillInventory(SkillsHarness.CLAUDE_CODE, (linked,)),),
                ),
            )
            with (
                patch("teatree.dash.views.skills._receipt_path", return_value=receipt_path),
                patch("teatree.dash.views.skills.SkillInventory.load", return_value=SkillInventory((), (), (), (), ())),
            ):
                response = self.client.get(reverse("dash:skills"))

        claude = response.content.decode().split('id="harness-claude-code"', 1)[1].split("</section>", 1)[0]
        assert "e2e-review" in claude
        assert "Not a linked git checkout" in claude
        assert "probe failed" not in claude
        assert "Version not known" not in claude

    def test_a_skill_in_the_image_tree_reads_image_build_while_another_checkout_without_origin_stays_unknown(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            image_tree = root / "src"
            image_skill = image_tree / "overlay" / "skills" / "t3-teatree"
            checkout = root / "workspace"
            checkout_skill = checkout / "skills" / "review"
            for tree, skill in ((image_tree, image_skill), (checkout, checkout_skill)):
                skill.mkdir(parents=True)
                make_git_repo(tree)
            probe = SkillProvenanceProbe(image_build=ImageBuild(image_tree.resolve(), "b" * 40))
            front_doors = {skill: root / ".claude" / "skills" / skill.name for skill in (image_skill, checkout_skill)}
            installed = []
            for skill, front_door in front_doors.items():
                front_door.parent.mkdir(parents=True, exist_ok=True)
                front_door.symlink_to(skill, target_is_directory=True)
                installed.append(
                    InstalledSkill(
                        skill.name, str(skill), "global", ("Claude Code",), None, None, None, probe.probe(front_door)
                    )
                )
            receipt_path = root / "inventory.json"
            write_inventory_receipt(
                receipt_path,
                SkillsInventoryReceipt(
                    SKILLS_RECEIPT_VERSION,
                    datetime.now(UTC),
                    SKILLS_CLI_VERSION,
                    (HarnessSkillInventory(SkillsHarness.CLAUDE_CODE, tuple(installed)),),
                ),
            )
            with (
                patch("teatree.dash.views.skills._receipt_path", return_value=receipt_path),
                patch("teatree.dash.views.skills.SkillInventory.load", return_value=SkillInventory((), (), (), (), ())),
            ):
                response = self.client.get(reverse("dash:skills"))

        claude = response.content.decode().split('id="harness-claude-code"', 1)[1].split("</section>", 1)[0]
        image_row = _installed_skill(claude, front_doors[image_skill])
        assert "Built into this TeaTree" in image_row
        assert "b" * 40 in image_row
        assert "not known" not in image_row
        assert "probe failed" not in image_row
        outside_row = _installed_skill(claude, front_doors[checkout_skill])
        assert ("Version not known", "", "warn", "") in badges(outside_row)
        assert "origin fetch failed" in outside_row

    def test_shipped_methodology_is_local_and_framework_requirements_are_external(self) -> None:
        with patch("teatree.dash.views.skills._receipt_path", return_value=Path("/nonexistent/skills/inventory.json")):
            html = self.client.get(reverse("dash:skills")).content.decode()

        diagnostics = html.split("<main", 1)[1].split('id="teatree-skills"', 1)[0]
        assert "verification-before-completion" not in diagnostics
        assert "writing-plans" not in diagnostics
        required = html.split('id="required-skills"', 1)[1].split("</section>", 1)[0]
        assert "Named in <code>apm.yml</code> and read from the installed ones" in required
        assert "t3:answerer -&gt; verification-before-completion" not in required
        assert "grilling" in required

    def test_refresh_is_post_only_and_invokes_explicit_receipt_refresh(self) -> None:
        with patch("teatree.dash.views.skills.refresh_inventory_receipt") as refresh:
            get_response = self.client.get(reverse("dash:skills_refresh"))
            post_response = self.client.post(reverse("dash:skills_refresh"))

        assert get_response.status_code == 405
        assert post_response.status_code == 302
        refresh.assert_called_once()

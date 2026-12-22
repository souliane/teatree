"""The schedule editor POSTs write through the sanctioned schedule seams."""

# test-path: cross-cutting — drives the dash schedule editor by URL over the core schedule models

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client, TransactionTestCase
from django.urls import reverse

from teatree.core.models import ConfigSetting, Mode, ModeSchedule, ModeScheduleSlot
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from teatree.loops.preset_seed import default_schedule_specs
from teatree.loops.schedule_editing import rename_schedule
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase


class _ScheduleFixture(TestCase):
    def setUp(self) -> None:
        self.schedule, _ = ModeSchedule.objects.get_or_create(name="dashsched")
        ModeScheduleSlot.objects.filter(schedule=self.schedule).delete()
        Mode.objects.update_or_create(name="present", defaults={"entries": {}})
        self.addCleanup(ConfigSetting.objects.clear, ACTIVE_SCHEDULE_SETTING)


class SchedulePostTestCase(_ScheduleFixture):
    def test_switching_the_active_schedule_persists(self) -> None:
        self.client.post(reverse("dash:schedule_activate"), {"schedule": "dashsched"})
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) == "dashsched"

    def test_clearing_the_active_schedule_persists(self) -> None:
        self.client.post(reverse("dash:schedule_activate"), {"schedule": "dashsched"})
        self.client.post(reverse("dash:schedule_activate"), {"schedule": "none"})
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) in {None, ""}

    def test_adding_a_slot_persists(self) -> None:
        self.client.post(
            reverse("dash:schedule_slot"),
            {"schedule": "dashsched", "days": ["0", "4"], "start_time": "09:30", "preset": "present"},
        )
        slot = ModeScheduleSlot.objects.get(schedule=self.schedule)
        assert slot.weekdays == {0, 4}
        assert slot.start_time.strftime("%H:%M") == "09:30"

    def test_removing_a_slot_persists(self) -> None:
        slot = ModeScheduleSlot.objects.create(
            schedule=self.schedule, days=[0], start_time="09:30", preset_name="present"
        )
        self.client.post(reverse("dash:schedule_slot_delete"), {"schedule": "dashsched", "slot_id": slot.pk})
        assert not ModeScheduleSlot.objects.filter(pk=slot.pk).exists()

    def test_a_slot_with_no_days_is_rejected(self) -> None:
        resp = self.client.post(
            reverse("dash:schedule_slot"),
            {"schedule": "dashsched", "start_time": "09:30", "preset": "present"},
        )
        assert resp.status_code == 400


class ScheduleLifecyclePostTestCase(_ScheduleFixture):
    CREATE = "/dash/presets/schedule/create/"
    RENAME = "/dash/presets/schedule/rename/"
    DELETE = "/dash/presets/schedule/delete/"

    def test_creating_a_calendar_preserves_the_active_calendar_and_audits_the_action(self) -> None:
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, self.schedule.name)
        with self.assertLogs("teatree.dash.audit", level="INFO") as logged:
            response = self.client.post(self.CREATE, {"name": "custom-week", "description": "A custom calendar."})

        assert response.status_code == 302
        calendar = ModeSchedule.objects.get(name="custom-week")
        assert calendar.description == "A custom calendar."
        assert not calendar.slots.exists()
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) == self.schedule.name
        assert any("action=schedule:create target=custom-week" in line for line in logged.output)

    def test_renaming_the_active_calendar_preserves_its_slots_and_metadata(self) -> None:
        self.schedule.timezone = "Europe/Berlin"
        self.schedule.description = "The existing hours."
        self.schedule.save(update_fields=["timezone", "description"])
        slot = ModeScheduleSlot.objects.create(
            schedule=self.schedule, days=[0, 4], start_time="09:30", preset_name="present"
        )
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, self.schedule.name)
        with self.assertLogs("teatree.dash.audit", level="INFO") as logged:
            response = self.client.post(self.RENAME, {"schedule": self.schedule.name, "new_name": "new-week"})

        assert response.status_code == 302
        self.schedule.refresh_from_db()
        slot.refresh_from_db()
        assert self.schedule.name == "new-week"
        assert self.schedule.description == "The existing hours."
        assert self.schedule.timezone == "Europe/Berlin"
        assert slot.schedule_id == self.schedule.pk
        assert slot.weekdays == {0, 4}
        assert slot.start_time.strftime("%H:%M") == "09:30"
        assert slot.preset_name == "present"
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) == "new-week"
        assert any(
            "action=schedule:rename target=dashsched" in line and "after=new-week" in line for line in logged.output
        )

    def test_renaming_an_inactive_calendar_does_not_switch_the_active_one(self) -> None:
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "some-other-calendar")

        response = self.client.post(self.RENAME, {"schedule": self.schedule.name, "new_name": "new-week"})

        assert response.status_code == 302
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) == "some-other-calendar"

    def test_duplicate_names_refuse_without_changing_either_calendar(self) -> None:
        other = ModeSchedule.objects.create(name="existing-week", description="Keep this.")
        for url, data in (
            (self.CREATE, {"name": other.name}),
            (self.RENAME, {"schedule": self.schedule.name, "new_name": other.name}),
        ):
            with self.subTest(url=url):
                response = self.client.post(url, data)
                assert response.status_code == 400
        self.schedule.refresh_from_db()
        other.refresh_from_db()
        assert self.schedule.name == "dashsched"
        assert other.description == "Keep this."

    def test_invalid_or_reserved_names_refuse_without_writes(self) -> None:
        before = list(ModeSchedule.objects.values_list("pk", "name"))
        for name in ("", "bad name", "bad/name", "none", "x" * 65):
            for url, data in (
                (self.CREATE, {"name": name}),
                (self.RENAME, {"schedule": self.schedule.name, "new_name": name}),
            ):
                with self.subTest(url=url, name=name):
                    response = self.client.post(url, data)
                    assert response.status_code == 400
        assert list(ModeSchedule.objects.values_list("pk", "name")) == before

    def test_a_missing_calendar_cannot_be_renamed(self) -> None:
        response = self.client.post(self.RENAME, {"schedule": "missing-calendar", "new_name": "new-week"})

        assert response.status_code == 400
        assert not ModeSchedule.objects.filter(name="new-week").exists()

    def test_collaborators_cannot_change_global_calendars(self) -> None:
        user = get_user_model().objects.create_user("schedule-collaborator")
        user.groups.add(Group.objects.get_or_create(name="collaborator")[0])
        self.client.force_login(user)
        for url in (self.CREATE, self.RENAME, self.DELETE):
            with self.subTest(url=url):
                response = self.client.post(
                    url, {"name": "new-week", "schedule": self.schedule.name, "new_name": "new-week"}
                )
                assert response.status_code == 403
        assert not ModeSchedule.objects.filter(name="new-week").exists()

    def test_writes_require_post_and_csrf(self) -> None:
        for url in (self.CREATE, self.RENAME, self.DELETE):
            with self.subTest(url=url):
                assert self.client.get(url).status_code == 405
                assert self.csrf_client().post(url, {"name": "new-week"}).status_code == 403
        assert not ModeSchedule.objects.filter(name="new-week").exists()

    def test_signed_out_callers_cannot_write_calendars(self) -> None:
        for url in (self.CREATE, self.RENAME, self.DELETE):
            with self.subTest(url=url):
                response = Client().post(
                    url, {"name": "new-week", "schedule": self.schedule.name, "new_name": "new-week"}
                )
                assert response.status_code in {302, 403}
        assert not ModeSchedule.objects.filter(name="new-week").exists()

    def test_the_editor_exposes_calendar_lifecycle_forms(self) -> None:
        response = self.client.get(reverse("dash:presets"))

        assert response.status_code == 200
        html = response.content.decode()
        assert f'action="{self.CREATE}"' in html
        assert f'action="{self.RENAME}"' in html
        assert f'action="{self.DELETE}"' in html
        assert '<label class="ac-label" for="new-schedule-name">New schedule name' in html

    def test_deleting_an_inactive_calendar_removes_its_slots_and_audits_the_action(self) -> None:
        slot = ModeScheduleSlot.objects.create(
            schedule=self.schedule, days=[0], start_time="09:30", preset_name="present"
        )
        with self.assertLogs("teatree.dash.audit", level="INFO") as logged:
            response = self.client.post(self.DELETE, {"schedule": self.schedule.name})

        assert response.status_code == 302
        assert not ModeSchedule.objects.filter(pk=self.schedule.pk).exists()
        assert not ModeScheduleSlot.objects.filter(pk=slot.pk).exists()
        assert any("action=schedule:delete target=dashsched" in line for line in logged.output)

    def test_an_active_calendar_cannot_be_deleted_even_with_confirmation(self) -> None:
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, self.schedule.name)
        response = self.client.post(self.DELETE, {"schedule": self.schedule.name, "confirm": "stop-dashsched"})

        assert response.status_code == 400
        assert ModeSchedule.objects.filter(pk=self.schedule.pk).exists()
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) == self.schedule.name

    def test_deleting_a_shipped_calendar_requires_its_exact_confirmation(self) -> None:
        name = default_schedule_specs()[0].name
        ModeSchedule.objects.get_or_create(name=name)
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, self.schedule.name)

        response = self.client.post(self.DELETE, {"schedule": name})
        assert response.status_code == 400
        assert ModeSchedule.objects.filter(name=name).exists()

        response = self.client.post(self.DELETE, {"schedule": name, "confirm": f"stop-{name}"})
        assert response.status_code == 302
        assert not ModeSchedule.objects.filter(name=name).exists()

    def test_slot_delete_still_refuses_a_slot_in_another_calendar(self) -> None:
        other = ModeSchedule.objects.create(name="other-calendar")
        slot = ModeScheduleSlot.objects.create(schedule=other, days=[0], start_time="09:30", preset_name="present")

        response = self.client.post(
            reverse("dash:schedule_slot_delete"), {"schedule": self.schedule.name, "slot_id": slot.pk}
        )

        assert response.status_code == 400
        assert ModeSchedule.objects.filter(pk=self.schedule.pk).exists()
        assert ModeSchedule.objects.filter(pk=other.pk).exists()
        assert ModeScheduleSlot.objects.filter(pk=slot.pk).exists()


class ScheduleRenameTransactionTestCase(TransactionTestCase):
    def test_reads_and_writes_inside_its_own_transaction(self) -> None:
        assert not connection.in_atomic_block
        schedule = ModeSchedule.objects.create(name="transaction-week")
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, schedule.name)
        observed: list[tuple[str, bool]] = []

        def observe(execute, sql, params, many, context):
            operation = sql.lstrip().split()[0].upper()
            if ModeSchedule._meta.db_table in sql and operation in {"SELECT", "UPDATE"}:
                observed.append((operation, connection.in_atomic_block))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(observe):
            renamed = rename_schedule(schedule.name, "transaction-renamed")

        assert renamed.pk == schedule.pk
        assert {operation for operation, _ in observed} == {"SELECT", "UPDATE"}
        assert all(inside for _, inside in observed)
        assert not connection.in_atomic_block
        assert ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING) == "transaction-renamed"

"""The worker proves itself to a slot's runner with a key the slot can read but never write."""

import stat
from pathlib import Path

import pytest

from teatree.agent_sandbox import trust
from teatree.agent_sandbox.trust import TrustKeys, sign, verify


def _keys(tmp_path: Path, name: str = "trust") -> TrustKeys:
    return TrustKeys(private=tmp_path / f"{name}.key", public=tmp_path / "published" / f"{name}.pub")


class TestTrustKeys:
    def test_a_signature_by_the_workers_key_verifies_against_the_published_key(self, tmp_path: Path) -> None:
        keys = _keys(tmp_path)
        keys.ensure()

        assert verify(keys.public, b"nonce", sign(keys.private, b"nonce"))

    def test_a_signature_over_another_challenge_is_refused(self, tmp_path: Path) -> None:
        keys = _keys(tmp_path)
        keys.ensure()

        assert not verify(keys.public, b"another", sign(keys.private, b"nonce"))

    def test_a_signature_by_a_different_key_is_refused(self, tmp_path: Path) -> None:
        genuine, forger = _keys(tmp_path, "genuine"), _keys(tmp_path / "other", "forger")
        genuine.ensure()
        forger.ensure()

        assert not verify(genuine.public, b"nonce", sign(forger.private, b"nonce"))

    def test_garbage_where_a_signature_belongs_is_refused_not_raised(self, tmp_path: Path) -> None:
        keys = _keys(tmp_path)
        keys.ensure()

        assert not verify(keys.public, b"nonce", b"not a signature")

    def test_a_missing_published_key_refuses_every_signature(self, tmp_path: Path) -> None:
        keys = _keys(tmp_path)
        keys.ensure()

        assert not verify(tmp_path / "absent.pub", b"nonce", sign(keys.private, b"nonce"))

    def test_ensure_keeps_the_private_key_and_republishes_the_public_one(self, tmp_path: Path) -> None:
        keys = _keys(tmp_path)
        keys.ensure()
        private_before = keys.private.read_bytes()
        keys.public.unlink()

        keys.ensure()

        assert keys.private.read_bytes() == private_before
        assert verify(keys.public, b"nonce", sign(keys.private, b"nonce"))

    def test_the_private_key_is_readable_by_its_owner_alone(self, tmp_path: Path) -> None:
        keys = _keys(tmp_path)
        keys.ensure()

        assert stat.S_IMODE(keys.private.stat().st_mode) == 0o600


class TestWhereTheKeysAre:
    def test_the_paths_come_from_the_environment_and_default_to_the_data_volume_and_the_trust_volume(self) -> None:
        assert TrustKeys.from_env({}) == TrustKeys(
            private=Path(trust.DEFAULT_PRIVATE_KEY), public=Path(trust.DEFAULT_PUBLIC_KEY)
        )
        assert TrustKeys.from_env({trust.PRIVATE_KEY_SETTING: "/k/p", trust.PUBLIC_KEY_SETTING: "/k/q"}) == TrustKeys(
            private=Path("/k/p"), public=Path("/k/q")
        )

    def test_init_makes_the_pair_where_the_environment_says(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(trust.PRIVATE_KEY_SETTING, str(tmp_path / "data" / "trust.key"))
        monkeypatch.setenv(trust.PUBLIC_KEY_SETTING, str(tmp_path / "published" / "worker.pub"))

        assert trust.main() == 0
        assert verify(tmp_path / "published" / "worker.pub", b"n", sign(tmp_path / "data" / "trust.key", b"n"))

    def test_check_succeeds_only_where_the_signing_key_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(trust.PRIVATE_KEY_SETTING, str(tmp_path / "data" / "trust.key"))
        monkeypatch.setenv(trust.PUBLIC_KEY_SETTING, str(tmp_path / "published" / "worker.pub"))

        assert trust.main(["--check"]) == 1
        trust.main([])
        assert trust.main(["--check"]) == 0

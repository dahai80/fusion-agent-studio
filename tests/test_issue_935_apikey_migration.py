import json

from agent_runtime import apikey_manager as apikey_mod
from agent_runtime.apikey_manager import ApiKeyConfig, ApiKeyManager, _hash_key


def test_to_dict_includes_key_hash():
    cfg = ApiKeyConfig(id="k1", key_hash="pbkdf2$1$salt$abc")
    assert cfg.to_dict()["key_hash"] == "pbkdf2$1$salt$abc"


def test_legacy_migration_preserves_key_hash(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(apikey_mod, "studio_home", lambda: fake_home)

    legacy_dir = fake_home
    legacy_raw = "fk-" + "a" * 48
    legacy_entry = {
        "id": "legacykey001",
        "name": "console",
        "key_prefix": legacy_raw[:10],
        "key_hash": _hash_key(legacy_raw),
        "permissions": ["agent:execute"],
        "allowed_agent_ids": [],
        "ip_whitelist": [],
        "created_at": 1.0,
        "expires_at": None,
        "last_used_at": None,
    }
    (legacy_dir / "apikeys_index.json").write_text(
        json.dumps([legacy_entry]), encoding="utf-8"
    )

    target = tmp_path / "island" / "apikeys"
    target.mkdir(parents=True)
    (target / "apikeys_index.json").write_text("[]", encoding="utf-8")

    mgr = ApiKeyManager(target)
    assert "legacykey001" in mgr._keys
    assert mgr._keys["legacykey001"].key_hash != "", "migration stripped key_hash"
    assert mgr._keys["legacykey001"].key_hash == legacy_entry["key_hash"]

    on_disk = json.loads((target / "apikeys_index.json").read_text(encoding="utf-8"))
    entry = next(e for e in on_disk if e["id"] == "legacykey001")
    assert entry["key_hash"] == legacy_entry["key_hash"]

    assert mgr.validate(legacy_raw)["valid"] is True


def test_roundtrip_created_key_survives_migration_reload(tmp_path, monkeypatch):
    fake_home = tmp_path / "home2"
    fake_home.mkdir()
    monkeypatch.setattr(apikey_mod, "studio_home", lambda: fake_home)

    island = tmp_path / "island2" / "apikeys"
    island.mkdir(parents=True)
    (island / "apikeys_index.json").write_text("[]", encoding="utf-8")

    mgr = ApiKeyManager(island)
    created = mgr.create(name="fresh", permissions=["agent:execute"])
    raw = created["key_secret"]
    assert mgr.validate(raw)["valid"] is True

    legacy_dir = fake_home
    (legacy_dir / "apikeys_index.json").write_text(
        json.dumps(
            [
                {
                    "id": "otherkey00000",
                    "name": "legacy",
                    "key_hash": _hash_key("fk-" + "b" * 48),
                    "permissions": [],
                    "allowed_agent_ids": [],
                    "ip_whitelist": [],
                    "created_at": 0.0,
                }
            ]
        ),
        encoding="utf-8",
    )

    reloaded = ApiKeyManager(island)
    assert reloaded.validate(raw)["valid"] is True

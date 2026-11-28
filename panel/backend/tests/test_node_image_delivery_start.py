"""Запуск ноды на доставленном образе: файлы на диске ноды — какие есть.

Доставка не меняет docker-compose.yml ноды, а compose по нему и по .env решает,
из какого образа запускать агента и пересоздавать ли контейнер. Скрипты исполняет
настоящий sh, docker подставной — он ведёт себя как compose на ноде, у которой тег
образа вписан в файл, .env кончается без перевода строки или плагин compose не
замечает смену образа под прежним именем.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import node_image_delivery as module  # noqa: E402

REPO = "ghcr.io/joliz1337/monitoring-node-api"
DELIVERED = f"{REPO}:dev"
OLD_IMAGE = "sha256:old"
NEW_IMAGE = "sha256:new"
FAILURE_LINE = "[node] контейнер агента не работает на доставленном образе"

# Состояние ноды — файлы в $FAKE_STATE: tags («имя id» построчно), container (id
# образа, на котором работает агент), calls (журнал вызовов)
FAKE_DOCKER = r"""#!/bin/sh
echo "$*" >> "$FAKE_STATE/calls"
image_id() { awk -v name="$1" '$1 == name { print $2 }' "$FAKE_STATE/tags"; }
drop_name() {
    awk -v name="$1" '$1 != name' "$FAKE_STATE/tags" > "$FAKE_STATE/tags.new"
    mv "$FAKE_STATE/tags.new" "$FAKE_STATE/tags"
}
# Образ агента, как его прочтёт compose: вписан в файл либо собран по тегу из .env
compose_image() {
    if [ -n "$FAKE_COMPOSE_IMAGE" ]; then
        echo "$FAKE_COMPOSE_IMAGE"
        return
    fi
    tag=$(sed -n 's/^MON_IMAGE_TAG=//p' .env 2>/dev/null | tail -n 1)
    echo "@@REPO@@:${tag:-latest}"
}
case "$1 $2" in
    "image inspect")
        id=$(image_id "$5")
        [ -n "$id" ] || exit 1
        echo "$id" ;;
    "inspect -f")
        case "$3" in
            *State.Running*) echo "true $(cat "$FAKE_STATE/container")" ;;
            *Config.Image*) echo "@@REPO@@:created-from" ;;
            *) cat "$FAKE_STATE/container" ;;
        esac ;;
    "tag "*)
        id=$(image_id "$2")
        [ -n "$id" ] || exit 1
        drop_name "$3"
        echo "$3 $id" >> "$FAKE_STATE/tags" ;;
    "rmi "*)
        drop_name "$2" ;;
    "images "*)
        awk '{ print $1 }' "$FAKE_STATE/tags" ;;
    "compose config")
        echo "nginx:alpine"
        compose_image ;;
    "compose up")
        wanted=$(image_id "$(compose_image)")
        if [ -z "$wanted" ]; then
            echo "pull access denied"
            exit 1
        fi
        case " $* " in
            *" --force-recreate "*) recreate=$FAKE_FORCE_RECREATE_WORKS ;;
            *) recreate=$FAKE_COMPOSE_SEES_NEW_IMAGE ;;
        esac
        [ "$recreate" = 1 ] && echo "$wanted" > "$FAKE_STATE/container"
        echo " Container monitoring-api  Healthy" ;;
esac
exit 0
"""
FAKE_CURL = "#!/bin/sh\nexit 0\n"


@unittest.skipIf(sys.platform == "win32", "скрипты исполняются в sh ноды, на Windows bash уходит в WSL-лаунчер")
class NodeScriptTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.node_dir = base / "monitoring-node"
        self.state = base / "state"
        stubs = base / "bin"
        for folder in (self.node_dir, self.state, stubs):
            folder.mkdir()
        for name, text in (("docker", FAKE_DOCKER.replace("@@REPO@@", REPO)), ("curl", FAKE_CURL)):
            stub = stubs / name
            stub.write_text(text)
            stub.chmod(0o755)
        self.shell_env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "FAKE_STATE": str(self.state)}
        self.env_file = self.node_dir / ".env"
        self.scratch = base

    def put_node(self, tags: dict[str, str], running: str = OLD_IMAGE, env: str = "NODE_API_PORT=9100\n") -> None:
        self.env_file.write_text(env)
        (self.state / "tags").write_text("".join(f"{name} {image}\n" for name, image in tags.items()))
        (self.state / "container").write_text(running + "\n")

    def tags(self) -> dict[str, str]:
        return dict(line.split() for line in (self.state / "tags").read_text().splitlines())

    def running(self) -> str:
        return (self.state / "container").read_text().strip()

    def calls(self) -> list[str]:
        calls = self.state / "calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def sh(self, command: str, **fake: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            command, shell=True, env={**self.shell_env, **fake}, capture_output=True, text=True, timeout=60,
        )


class StartOnDeliveredImageTest(NodeScriptTestCase):
    def start(
        self, compose_image: str = "", sees_new_image: bool = True, force_recreate_works: bool = True,
    ) -> subprocess.CompletedProcess:
        with mock.patch.object(module, "NODE_DIR", str(self.node_dir)):
            command = module._start_command("dev")
        return self.sh(
            command,
            FAKE_COMPOSE_IMAGE=compose_image,
            FAKE_COMPOSE_SEES_NEW_IMAGE="1" if sees_new_image else "0",
            FAKE_FORCE_RECREATE_WORKS="1" if force_recreate_works else "0",
        )

    def assert_started(self, result: subprocess.CompletedProcess) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.running(), NEW_IMAGE)
        self.assertEqual(result.stdout.splitlines()[-1], "[node] нода поднята на доставленном образе")

    def test_node_of_current_version_is_recreated_by_plain_up(self):
        self.put_node({DELIVERED: NEW_IMAGE}, env="NODE_API_PORT=9100\nMON_IMAGE_TAG=dev\n")

        self.assert_started(self.start())

        self.assertEqual(self.tags(), {DELIVERED: NEW_IMAGE})
        self.assertFalse([call for call in self.calls() if "--force-recreate" in call])

    def test_tag_written_into_compose_file_gets_the_delivered_image(self):
        self.put_node({f"{REPO}:latest": OLD_IMAGE, DELIVERED: NEW_IMAGE})

        self.assert_started(self.start(compose_image=f"{REPO}:latest"))

        self.assertEqual(self.tags()[f"{REPO}:latest"], NEW_IMAGE)

    def test_compose_file_without_registry_name_gets_the_delivered_image(self):
        self.put_node({"monitoring-node-api": OLD_IMAGE, DELIVERED: NEW_IMAGE})

        self.assert_started(self.start(compose_image="monitoring-node-api"))

    def test_env_without_trailing_newline_keeps_its_last_line(self):
        self.put_node({f"{REPO}:latest": OLD_IMAGE, DELIVERED: NEW_IMAGE}, env="NODE_API_PORT=9100")

        self.assert_started(self.start())

        self.assertEqual(self.env_file.read_text(), "NODE_API_PORT=9100\nMON_IMAGE_TAG=dev\n")

    def test_tag_of_another_channel_is_replaced_in_place(self):
        self.put_node({DELIVERED: NEW_IMAGE}, env="MON_IMAGE_TAG=latest\nNODE_API_PORT=9100\n")

        self.assert_started(self.start())

        self.assertEqual(self.env_file.read_text(), "MON_IMAGE_TAG=dev\nNODE_API_PORT=9100\n")

    def test_compose_that_misses_the_new_image_is_made_to_recreate(self):
        self.put_node({DELIVERED: NEW_IMAGE}, env="MON_IMAGE_TAG=dev\n")

        self.assert_started(self.start(sees_new_image=False))

        self.assertIn("compose up -d --force-recreate api", self.calls())

    def test_agent_left_on_old_image_is_a_failure_that_names_both_images(self):
        self.put_node({f"{REPO}:latest": OLD_IMAGE, DELIVERED: NEW_IMAGE})

        result = self.start(compose_image=f"{REPO}:latest", sees_new_image=False, force_recreate_works=False)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.running(), OLD_IMAGE)
        self.assertEqual(
            result.stdout.splitlines()[-1],
            f"{FAILURE_LINE}: compose ждёт {REPO}:latest, контейнер создан из {REPO}:created-from",
        )

    def test_node_is_not_restarted_when_the_image_did_not_arrive(self):
        self.put_node({f"{REPO}:latest": OLD_IMAGE})

        result = self.start()

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"образа {DELIVERED} на ноде нет", result.stdout)
        self.assertFalse([call for call in self.calls() if call.startswith("compose up")])
        self.assertEqual(self.env_file.read_text(), "NODE_API_PORT=9100\n")


class CleanupKeepsRunningImageTest(NodeScriptTestCase):
    def cleanup(self) -> subprocess.CompletedProcess:
        command = module._sh(
            module._CLEANUP_SCRIPT, str(self.scratch / "archive.tar.gz"), "drop",
            str(self.scratch / "legacy.tar.gz"), f"{module.REMOTE_PREFIX}*.tar.gz", DELIVERED, module.NODE_IMAGE_REPOS,
        )
        return self.sh(command)

    def test_name_compose_runs_the_agent_from_is_kept(self):
        self.put_node(
            {DELIVERED: NEW_IMAGE, f"{REPO}:latest": NEW_IMAGE, f"{REPO}:rollback": OLD_IMAGE}, running=NEW_IMAGE,
        )

        self.cleanup()

        self.assertEqual(self.tags(), {DELIVERED: NEW_IMAGE, f"{REPO}:latest": NEW_IMAGE})

    def test_names_of_other_images_are_removed(self):
        self.put_node({DELIVERED: NEW_IMAGE, f"{REPO}:latest": OLD_IMAGE, "monitoring-node-api:latest": OLD_IMAGE},
                      running=NEW_IMAGE)

        self.cleanup()

        self.assertEqual(self.tags(), {DELIVERED: NEW_IMAGE})


if __name__ == "__main__":
    unittest.main()

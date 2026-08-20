import unittest

from container_runtime import RuntimeUnavailable, resolve_container_runtime


class ContainerRuntimeTests(unittest.TestCase):
    def available(self, *names):
        return lambda name: f"/usr/bin/{name}" if name in names else None

    def test_prefers_podman_then_docker(self):
        self.assertEqual(resolve_container_runtime(which=self.available("podman", "docker"), environ={}), "podman")
        self.assertEqual(resolve_container_runtime(which=self.available("docker"), environ={}), "docker")

    def test_explicit_runtime_wins(self):
        self.assertEqual(resolve_container_runtime("docker", which=self.available("docker"), environ={}), "docker")

    def test_shared_environment_override_wins(self):
        self.assertEqual(resolve_container_runtime(which=self.available("docker"), environ={"M2_CONTAINER_RUNTIME": "docker"}), "docker")

    def test_missing_runtime_fails(self):
        with self.assertRaises(RuntimeUnavailable):
            resolve_container_runtime(which=self.available(), environ={})


if __name__ == "__main__":
    unittest.main()

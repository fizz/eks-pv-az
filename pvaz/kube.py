"""kubectl, through the executor."""

import json


class Kube:
    def __init__(self, executor, context=None):
        self.executor = executor
        self.context = context

    def _argv(self, namespace, *rest):
        argv = ["kubectl"]
        if self.context:
            argv += ["--context", self.context]
        if namespace:
            argv += ["-n", namespace]
        return argv + list(rest)

    def list(self, resource, namespace=None, all_namespaces=False):
        rest = ["get", resource] + (["--all-namespaces"] if all_namespaces else []) + ["-o", "json"]
        out = self.executor.run(self._argv(namespace, *rest))
        return json.loads(out).get("items") or []

    def get(self, resource, name, namespace=None):
        out = self.executor.run(self._argv(namespace, "get", resource, name, "--ignore-not-found", "-o", "json"))
        return json.loads(out) if out.strip() else None

    def patch(self, resource, name, patch, namespace=None):
        self.executor.run(self._argv(namespace, "patch", resource, name, "--type", "merge",
                                     "-p", json.dumps(patch, sort_keys=True)))

    def create(self, obj):
        out = self.executor.run(self._argv(None, "create", "-f", "-", "-o", "json"),
                                stdin=json.dumps(obj, sort_keys=True))
        return json.loads(out) if out.strip() else None

    def delete(self, resource, name, namespace=None):
        self.executor.run(self._argv(namespace, "delete", resource, name, "--wait=false"))

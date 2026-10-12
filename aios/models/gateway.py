"""The seam between the run layer (V2) and the model layer (V1).

Every model call a run makes goes through a `ModelGateway`. Today there is exactly one
implementation, `InProcessModelGateway`, which forwards to `AIRuntime` directly; that is
what makes a model call look like a plain function call.

The reason this exists as an interface rather than as those four direct calls is that
they are *the only* place the run layer touches the model layer. Naming them turns
"V2 depends on V1" from a fact scattered across `services/platform.py` into one
replaceable seam, so an RPC-backed implementation becomes an additive change instead of
a rewrite. See docs/architecture/architecture.md "vertical services".

What is deliberately *not* here: parameter validation, idempotency, source validation,
resource admission and the profile allowlist. `AIRuntime.submit` already performs them,
and the gateway does not restate them - doing so would create a second place to keep in
sync and make the split look safer than it is.
"""


class ModelGateway:
    """Submitting a model call, polling it, cancelling it, and resolving a profile name."""

    def submit(self, app, params, operation, *, messages, tools):
        raise NotImplementedError

    def get(self, app, task_id):
        raise NotImplementedError

    def cancel(self, app, task_id):
        raise NotImplementedError

    def resolve_profile(self, app, category, requested=None):
        raise NotImplementedError

    def model_identity(self, profile):
        raise NotImplementedError


class InProcessModelGateway(ModelGateway):
    """Forwards to an `AIRuntime` in the same process. The default."""

    def __init__(self, runtime):
        self.runtime = runtime

    def submit(self, app, params, operation, *, messages, tools):
        return self.runtime.submit(app, params, operation,
                                   messages_override=messages, tools=tools)

    def get(self, app, task_id):
        return self.runtime.get(app, task_id)

    def cancel(self, app, task_id):
        return self.runtime.cancel(app, task_id)

    def resolve_profile(self, app, category, requested=None):
        return self.runtime.resolve_profile(app, category, requested)

    def model_identity(self, profile):
        return self.runtime.model_identity(profile)

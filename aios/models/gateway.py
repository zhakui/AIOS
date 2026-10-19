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

    def output_ceiling(self, profile):
        """The largest `max_tokens` this profile accepts, for the run layer to check against.

        The run layer needs this before it charges a budget, and the model layer needs the
        same number when it submits. If each layer kept its own constant they would drift,
        and the failure mode is the worst kind: the run layer refuses a request the model
        would have accepted, so a declared ceiling silently does nothing.
        """
        raise NotImplementedError

    def profile_capabilities(self, profile):
        """What this profile declares it can do, e.g. {"generation", "reasoning"}.

        Read rather than inferred from whether a call happened to work: a backend that
        accepts and ignores `reasoning_effort` looks exactly like one that honours it.
        """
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

    def output_ceiling(self, profile):
        return self.runtime.output_ceiling(profile)

    def profile_capabilities(self, profile):
        return self.runtime.profile_capabilities(profile)

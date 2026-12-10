"""Typed refusal to provision a sandbox, visible to the tool.call boundary."""


class SandboxFault(RuntimeError):
    """The sandbox could not be provisioned, so nothing was sent to it.

    Raised by a sandbox driver for a deterministic configuration fault (for
    example a missing Kubernetes RuntimeClass). Retrying cannot fix it, so the
    tool.call Activity settles it as a terminal failure carrying ``code``
    instead of an anonymous handler error. ``diagnostic`` is operator-facing
    and must not contain secrets.
    """

    def __init__(self, code: str, diagnostic: str = "") -> None:
        super().__init__(diagnostic or code)
        self.code = code
        self.diagnostic = diagnostic or code


__all__ = ["SandboxFault"]

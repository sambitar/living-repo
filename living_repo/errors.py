"""Domain exceptions for living-repo."""


class LivingRepoError(Exception):
    """Base class for living-repo failures."""


class ConfigError(LivingRepoError):
    """The repository's living-repo configuration is missing or invalid."""


class MetadataError(LivingRepoError):
    """A contract description does not carry exactly one valid metadata block."""


class ClaimError(LivingRepoError):
    """A contract contains an unsupported or unsafe claim."""


class ScopeError(LivingRepoError):
    """A path or pattern escapes the claimed scope."""


class RtgitError(LivingRepoError):
    """An RTGit command or contract file was unusable."""


class ContractAlreadyClaimed(RtgitError):
    """The contract already has an assignee."""


class CheckoutError(LivingRepoError):
    """A Checkout, lock, or git operation could not be completed safely."""


class SetupError(LivingRepoError):
    """Configuration, repository, or contract metadata is unusable; abort the run."""

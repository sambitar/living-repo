"""Living Repo: self-maintaining Git repositories powered by RTGit and SKL."""

from .contracts import (
    ProposedEdit,
    RunOutcome,
    VerificationInput,
    VerificationVerdict,
    WorkInput,
    WorkOrder,
)
from .engine import LivingEngine
from .errors import (
    CheckoutError,
    ClaimError,
    ConfigError,
    ContractAlreadyClaimed,
    LivingRepoError,
    MetadataError,
    RtgitError,
    ScopeError,
    SetupError,
)
from .rtgit import CliRtgitGateway, MemoryRtgitGateway, RtgitGateway

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "CheckoutError",
    "ClaimError",
    "CliRtgitGateway",
    "ConfigError",
    "ContractAlreadyClaimed",
    "LivingEngine",
    "LivingRepoError",
    "MemoryRtgitGateway",
    "MetadataError",
    "ProposedEdit",
    "RtgitError",
    "RtgitGateway",
    "RunOutcome",
    "ScopeError",
    "SetupError",
    "VerificationInput",
    "VerificationVerdict",
    "WorkInput",
    "WorkOrder",
]

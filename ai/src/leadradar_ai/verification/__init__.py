"""Quote verification package public exports."""

from leadradar_ai.verification.quotes import find_quote, normalize
from leadradar_ai.verification.verify import VerificationResult, verify_extraction

__all__ = ["VerificationResult", "find_quote", "normalize", "verify_extraction"]

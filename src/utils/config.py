"""Configuration management with Pydantic validation.

This module provides type-safe configuration loading from environment
variables with validation and security checks.
"""

from decimal import Decimal
from typing import List, Optional
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from src.utils.networks import validate_network, get_supported_networks

# Protocols with a working deposit/withdraw/balance path in
# ProtocolActionExecutor. "Morpho" = the allowlisted MetaMorpho vault.
EXECUTABLE_PROTOCOLS = frozenset({"Aave V3", "Moonwell", "Morpho"})

# Base blocks run about 10% full: 0.001 gwei is the median tip and 0.01 beats
# nine in ten. 0.1 beat that even while Moonwell was being drained (2026-08-27).
DEFAULT_PRIORITY_FEE_GWEI = Decimal("0.01")
DEFAULT_EXIT_PRIORITY_FEE_GWEI = Decimal("0.1")


class Settings(BaseSettings):
    """MAMMON configuration settings.

    All settings are loaded from environment variables with
    type validation and security checks.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,  # Allow uppercase env vars to match lowercase fields
        extra="ignore",
    )

    # Blockchain Configuration
    cdp_api_key: str = Field(..., description="Coinbase CDP API key")
    cdp_api_secret: str = Field(..., description="Coinbase CDP API secret")
    cdp_wallet_secret: str = Field(..., description="CDP wallet secret (base64-encoded, NEVER commit!)")
    cdp_account_name: str = Field(
        default="mammon-hot",
        description=(
            "Stable CDP MPC Server Wallet account name. This is the persistence "
            "handle: the same name always resolves to the same address. Changing "
            "it points MAMMON at a DIFFERENT (likely empty) account."
        ),
    )
    cdp_expected_address: Optional[str] = Field(
        default=None,
        description=(
            "Optional safety check. If set, the address resolved from "
            "cdp_account_name must match this exactly, or startup fails. "
            "Set this to your funded address to prevent a typo'd account "
            "name from silently running against an empty wallet."
        ),
    )
    cdp_wallet_id: Optional[str] = Field(
        default=None,
        description="DEPRECATED (unused). Superseded by cdp_account_name.",
    )
    wallet_seed: Optional[str] = Field(
        default=None,
        description=(
            "BIP39 mnemonic for LocalWalletProvider (NEVER commit!). "
            "Required only when use_local_wallet is True; CDP MPC custody "
            "needs no local key material. Validated in check_wallet_custody."
        ),
    )
    wallet_id: Optional[str] = Field(
        default=None,
        description="DEPRECATED (unused). Superseded by cdp_account_name.",
    )
    base_rpc_url: str = Field(
        default="https://sepolia.base.org",
        description="Base network RPC URL",
    )
    network: str = Field(
        default="base-sepolia",
        description="Network to connect to (base-sepolia, base-mainnet, arbitrum-sepolia, arbitrum-mainnet)",
    )

    # AI Configuration
    anthropic_api_key: str = Field(..., description="Anthropic API key for Claude")

    # Security Limits (USD values)
    max_transaction_value_usd: Decimal = Field(
        default=Decimal("1000"),
        description="Maximum single transaction value",
        ge=0,
    )
    daily_spending_limit_usd: Decimal = Field(
        default=Decimal("5000"),
        description="Maximum daily spending limit",
        ge=0,
    )
    approval_threshold_usd: Decimal = Field(
        default=Decimal("100"),
        description="Transaction amount requiring approval",
        ge=0,
    )
    x402_daily_budget_usd: Decimal = Field(
        default=Decimal("50"),
        description="Daily budget for x402 service purchases",
        ge=0,
    )
    max_gas_price_gwei: Decimal = Field(
        default=Decimal("100"),
        description="Maximum gas price in gwei (reject transactions if exceeded)",
        ge=0,
    )

    # Live wallet safety latch (enforced by WalletManager on the running path)
    wallet_auto_pause: bool = Field(
        default=True,
        description=(
            "Auto-pause the wallet on a cumulative spending-limit breach; "
            "latches until an operator resumes it"
        ),
    )
    max_wallet_balance_usd: Decimal = Field(
        default=Decimal("2000"),
        description=(
            "Hot-wallet balance cap (USD). Exceeding it emits a WARN alert to "
            "move excess to cold storage; not enforced as a hard block"
        ),
        ge=0,
    )

    # Circuit breaker (WS3): halt the autonomous loop on repeated cycle failures
    circuit_breaker_consecutive_failures: int = Field(
        default=3,
        description="Consecutive failed cycles that trip the circuit breaker",
        ge=1,
        le=20,
    )
    circuit_breaker_max_failures_per_day: int = Field(
        default=10,
        description="Failed cycles within 24h that trip the circuit breaker",
        ge=1,
    )
    recovery_max_gas_usd: Decimal = Field(
        default=Decimal("1"),
        description=(
            "Max gas (USD) to spend re-deploying stranded funds; recovery "
            "bypasses the normal minimum-profit gate"
        ),
        ge=0,
    )

    # Monitoring / alerting (WS4)
    alert_rate_limit_per_hour: int = Field(
        default=20,
        description="Max non-critical alerts per rolling hour",
        ge=1,
    )
    heartbeat_file: str = Field(
        default="data/heartbeat.json",
        description="Path where the autonomous loop writes its liveness heartbeat",
    )
    heartbeat_max_age_seconds: int = Field(
        default=10800,
        description="Heartbeat age (s) beyond which the dead-man checker alerts",
        ge=60,
    )

    # Tiered Wallet Security Configuration (Phase 5)
    wallet_tier: str = Field(
        default="hot",
        description="Active wallet tier: hot, warm, or cold",
    )

    # Hot Wallet (Tier 1) Limits
    hot_wallet_address: Optional[str] = Field(
        default=None,
        description="Hot wallet address (public only - seed injected at runtime)",
    )
    hot_wallet_max_balance_usd: Decimal = Field(
        default=Decimal("2000"),
        description="Maximum balance allowed in hot wallet (USD)",
        ge=0,
    )
    hot_wallet_max_transaction_usd: Decimal = Field(
        default=Decimal("500"),
        description="Maximum single transaction for hot wallet (USD)",
        ge=0,
    )
    hot_wallet_daily_limit_usd: Decimal = Field(
        default=Decimal("1000"),
        description="Daily spending limit for hot wallet (USD)",
        ge=0,
    )
    hot_wallet_auto_pause: bool = Field(
        default=True,
        description=(
            "DEPRECATED/parked: the tiered HotWalletProvider is not on the live "
            "path. Use wallet_auto_pause instead (enforced by WalletManager)."
        ),
    )

    # Warm Wallet (Tier 2) Limits
    warm_wallet_address: Optional[str] = Field(
        default=None,
        description="Warm wallet address (requires approval for transactions)",
    )
    warm_wallet_max_transaction_usd: Decimal = Field(
        default=Decimal("5000"),
        description="Maximum single transaction for warm wallet (USD)",
        ge=0,
    )
    warm_wallet_daily_limit_usd: Decimal = Field(
        default=Decimal("10000"),
        description="Daily spending limit for warm wallet (USD)",
        ge=0,
    )
    warm_wallet_approval_timeout_hours: int = Field(
        default=24,
        description="Hours to wait for warm wallet approval before timeout",
        ge=1,
        le=168,
    )

    # Cold Wallet (Tier 3) - Manual only
    cold_wallet_address: Optional[str] = Field(
        default=None,
        description="Cold wallet address (Ledger - manual operations only)",
    )

    # Security Features
    contract_whitelist_strict: bool = Field(
        default=True,
        description="Block transactions to non-whitelisted contracts",
    )
    eip7702_detection_enabled: bool = Field(
        default=True,
        description="Detect and block EIP-7702 delegation attacks",
    )
    permit2_detection_enabled: bool = Field(
        default=True,
        description="Detect and warn about Permit2 operations",
    )

    # Approval Server Configuration
    approval_server_port: int = Field(
        default=8080,
        description="Port for web approval dashboard API",
        ge=1024,
        le=65535,
    )
    approval_server_token: Optional[str] = Field(
        default=None,
        description="Bearer token for approval server authentication",
    )

    # Local Wallet Configuration
    use_local_wallet: bool = Field(
        default=True,
        description=(
            "Custody mode. True: LocalWalletProvider, deriving a key from "
            "wallet_seed on this machine. False: CDP MPC Server Wallet, where "
            "keys stay in Coinbase's TEE and no seed is needed. Default stays "
            "True for now; flip to False after funding the account named by "
            "cdp_account_name (see scripts/cdp_show_account.py)."
        ),
    )
    max_priority_fee_gwei: Decimal = Field(
        default=Decimal("2"),
        description="Ceiling on both priority fees below, in gwei",
        ge=0,
    )
    priority_fee_gwei: Decimal = Field(
        default=DEFAULT_PRIORITY_FEE_GWEI,
        description="Priority fee for deposits and rebalances, in gwei",
        ge=0,
    )
    exit_priority_fee_gwei: Decimal = Field(
        default=DEFAULT_EXIT_PRIORITY_FEE_GWEI,
        description="Priority fee for emergency withdrawals, in gwei",
        ge=0,
    )
    gas_buffer_simple: float = Field(
        default=1.5,
        description="Gas buffer multiplier for simple operations (<50k gas)",
        ge=1.0,
        le=3.0,
    )
    gas_buffer_moderate: float = Field(
        default=1.3,
        description="Gas buffer multiplier for moderate operations (50k-200k gas)",
        ge=1.0,
        le=3.0,
    )
    gas_buffer_complex: float = Field(
        default=1.2,
        description="Gas buffer multiplier for complex operations (>200k gas)",
        ge=1.0,
        le=3.0,
    )

    # Environment
    environment: str = Field(
        default="development",
        description="Environment: development, staging, production",
    )
    log_level: str = Field(
        default="INFO",
        description="Logging level: DEBUG, INFO, WARNING, ERROR",
    )

    # Database
    database_url: str = Field(
        default="sqlite:///mammon.db",
        description="Database connection URL",
    )

    # Monitoring (Optional)
    alert_webhook: Optional[str] = Field(
        None,
        description="Webhook URL for alerts",
    )
    sentry_dsn: Optional[str] = Field(
        None,
        description="Sentry DSN for error tracking",
    )

    # Safety Features
    dry_run_mode: bool = Field(
        default=True,
        description="Enable dry-run mode (simulates transactions, no real execution)",
    )

    # Chainlink Oracle Configuration
    chainlink_enabled: bool = Field(
        default=True,
        description="Enable Chainlink price oracles (use mock oracle if False)",
    )
    chainlink_price_network: str = Field(
        default="base-mainnet",
        description="Network to query Chainlink prices from (typically base-mainnet for reliability)",
    )
    chainlink_cache_ttl_seconds: int = Field(
        default=300,
        description="Chainlink price cache TTL in seconds (5 minutes default)",
        ge=60,  # Minimum 1 minute
        le=3600,  # Maximum 1 hour
    )
    chainlink_max_staleness_seconds: int = Field(
        default=3600,
        description="Maximum acceptable age for Chainlink prices (1 hour default)",
        ge=300,  # Minimum 5 minutes
        le=86400,  # Maximum 24 hours
    )
    chainlink_fallback_to_mock: bool = Field(
        default=True,
        description="Fallback to mock oracle if Chainlink unavailable",
    )
    base_mainnet_rpc_url: str = Field(
        default="https://mainnet.base.org",
        description="Base Mainnet RPC URL for price oracle queries (read-only)",
    )

    # Premium RPC Configuration (Sprint 4 Priority 2)
    alchemy_api_key: Optional[str] = Field(
        default=None,
        description="Alchemy API key for premium RPC access (optional, improves reliability)",
    )
    quicknode_endpoint: Optional[str] = Field(
        default=None,
        description="QuickNode endpoint URL for backup RPC (optional)",
    )

    # RPC Rate Limiting (requests per second)
    alchemy_rate_limit_per_second: int = Field(
        default=100,
        description="Alchemy rate limit (RPS)",
        ge=1,
        le=1000,
    )
    quicknode_rate_limit_per_second: int = Field(
        default=25,
        description="QuickNode rate limit (RPS)",
        ge=1,
        le=1000,
    )
    public_rate_limit_per_second: int = Field(
        default=10,
        description="Public RPC rate limit (RPS)",
        ge=1,
        le=100,
    )

    # Protocol Scanning Configuration (Performance Optimization)
    morpho_max_markets: int = Field(
        default=20,
        description="Maximum Morpho markets to scan (limits from 100+ to improve scan speed)",
        ge=5,
        le=100,
    )
    aerodrome_max_pools: int = Field(
        default=10,
        description="Maximum Aerodrome pools to scan",
        ge=5,
        le=50,
    )
    supported_tokens: str = Field(
        default="ETH,WETH,USDC,USDT,DAI,BTC,WBTC",
        description="Comma-separated list of supported tokens with Chainlink feeds",
    )
    supported_protocols: str = Field(
        default="Aave V3,Moonwell",
        description=(
            "Comma-separated protocols the strategy may trade into/out of "
            "(also the idle-deploy allowlist). Allowed: Aave V3, Moonwell, Morpho"
        ),
    )

    # Morpho vault guard bounds (src/protocols/morpho_vault.py). A vault whose
    # on-chain timelock drops below the floor or fee rises above the ceiling is
    # excluded from scans and refused new deposits.
    morpho_vault_min_timelock_seconds: int = Field(
        default=604800,
        description="Minimum MetaMorpho timelock (seconds) to accept deposits",
        ge=86400,
        le=2592000,
    )
    morpho_vault_max_fee: Decimal = Field(
        default=Decimal("0.05"),
        description="Maximum MetaMorpho performance fee (fraction) to accept deposits",
        ge=Decimal("0"),
        le=Decimal("0.5"),
    )

    # Liquidity gates (src/strategies/liquidity_policy.py). A venue must pass the
    # enter_* rules to receive a deposit; exit_* rules judge venues we hold.
    liquidity_enter_max_utilization: Decimal = Field(
        default=Decimal("0.92"),
        description="Deposit only below this utilization (fraction)",
        gt=Decimal("0"),
        le=Decimal("1"),
    )
    liquidity_enter_min_withdrawable_usd: Decimal = Field(
        default=Decimal("5000000"),
        description="Deposit only if the venue can pay out at least this much (USD)",
        ge=0,
    )
    liquidity_enter_position_multiple: Decimal = Field(
        default=Decimal("1000"),
        description="...and at least this many times our position",
        ge=0,
    )
    liquidity_exit_min_withdrawable_usd: Decimal = Field(
        default=Decimal("1000000"),
        description="Exit verdict when the venue can pay out less than this (USD)",
        ge=0,
    )
    liquidity_exit_position_multiple: Decimal = Field(
        default=Decimal("100"),
        description="...or less than this many times our position",
        ge=0,
    )
    liquidity_exit_utilization: Decimal = Field(
        default=Decimal("0.95"),
        description="Exit verdict at or above this utilization on consecutive checks",
        gt=Decimal("0"),
        le=Decimal("1"),
    )
    liquidity_exit_consecutive_checks: int = Field(
        default=2,
        description="Consecutive high-utilization checks needed for an exit verdict",
        ge=1,
    )
    # Fast monitor of the venues we hold (src/agents/liquidity_monitor.py). It
    # always checks and alerts; it only withdraws when auto exit is switched on.
    liquidity_auto_exit: bool = Field(
        default=False,
        description="Withdraw automatically when a held venue gets an exit verdict",
    )
    liquidity_monitor_interval_seconds: int = Field(
        default=300,
        description="Seconds between checks of held venues",
        ge=60,
        le=3600,
    )
    liquidity_exit_min_usd: Decimal = Field(
        default=Decimal("5"),
        description="Smallest withdrawal worth its gas (USD)",
        gt=0,
    )
    liquidity_exit_max_tx_per_day: int = Field(
        default=6,
        description="Most automatic exit transactions in any 24 hours",
        ge=1,
        le=50,
    )

    # Aerodrome BitQuery Integration (Phase 4 Sprint 4)
    aerodrome_use_bitquery: bool = Field(
        default=True,
        description="Use BitQuery API for fast Aerodrome pool discovery (recommended)",
    )
    bitquery_api_key: Optional[str] = Field(
        default=None,
        description="BitQuery API key (optional - free tier works without key)",
    )
    aerodrome_min_tvl_usd: Decimal = Field(
        default=Decimal("10000"),
        description="Minimum TVL filter for Aerodrome pools (USD)",
        ge=0,
    )
    aerodrome_min_volume_24h: Decimal = Field(
        default=Decimal("100"),
        description="Minimum 24h volume filter for Aerodrome pools (USD)",
        ge=0,
    )
    aerodrome_token_whitelist: str = Field(
        default="USDC,WETH,USDT,DAI,WBTC,AERO",
        description="Comma-separated list of tokens for Aerodrome pool filtering",
    )

    # Circuit Breaker Settings
    rpc_failure_threshold: int = Field(
        default=3,
        description="Consecutive failures before circuit breaker opens",
        ge=1,
        le=10,
    )
    rpc_recovery_timeout: int = Field(
        default=60,
        description="Seconds before circuit breaker attempts recovery",
        ge=30,
        le=300,
    )

    # Gradual Rollout Configuration
    premium_rpc_enabled: bool = Field(
        default=False,
        description="Enable premium RPC endpoints (requires alchemy_api_key)",
    )
    premium_rpc_percentage: int = Field(
        default=10,
        description="Percentage of requests routed to premium RPC (0-100)",
        ge=0,
        le=100,
    )

    # RPC Health Monitoring
    rpc_health_check_interval: int = Field(
        default=60,
        description="Interval in seconds for RPC endpoint health checks",
        ge=30,
        le=600,
    )

    # ScheduledOptimizer Configuration (Phase 4 Sprint 2)
    scan_interval_hours: int = Field(
        default=4,
        description="Hours between automated yield scans",
        ge=1,
        le=24,
    )
    max_rebalances_per_day: int = Field(
        default=5,
        description="Maximum automated rebalances per 24-hour period",
        ge=1,
        le=20,
    )
    max_gas_per_day_usd: Decimal = Field(
        default=Decimal("50"),
        description="Maximum gas spending per 24-hour period (USD)",
        ge=0,
    )
    min_profit_usd: Decimal = Field(
        default=Decimal("10"),
        description="Minimum annual profit required to execute rebalance (USD)",
        ge=0,
    )
    min_apy_improvement: Decimal = Field(
        default=Decimal("0.5"),
        description="Minimum APY improvement required (percentage points)",
        ge=0,
    )
    min_rebalance_amount: Decimal = Field(
        default=Decimal("100"),
        description="Minimum amount for rebalance consideration (USD)",
        ge=0,
    )
    max_break_even_days: int = Field(
        default=30,
        description="Maximum acceptable days to break even on gas costs",
        ge=1,
        le=365,
    )
    max_cost_pct: Decimal = Field(
        default=Decimal("0.01"),
        description="Maximum gas cost as percentage of rebalance amount (1% = 0.01)",
        ge=0,
        le=Decimal("0.1"),
    )

    @field_validator("cdp_api_key", "cdp_api_secret", "anthropic_api_key")
    @classmethod
    def validate_required_secrets(cls, v: str, info) -> str:
        """Validate that required secrets are not placeholder values.

        Args:
            v: Field value
            info: Validation info

        Returns:
            Validated value

        Raises:
            ValueError: If value is a placeholder
        """
        if not v or v.startswith("your_") or v.endswith("_here"):
            raise ValueError(
                f"{info.field_name} must be set to a real value, not a placeholder"
            )
        return v

    @field_validator("wallet_seed")
    @classmethod
    def validate_wallet_seed(cls, v: Optional[str]) -> Optional[str]:
        """Validate wallet seed is a proper BIP39 mnemonic phrase, if present.

        An absent seed is valid here: CDP MPC custody requires no local key
        material. Whether a seed is actually *required* is a cross-field
        question answered by check_wallet_custody, since use_local_wallet is
        declared after this field and so is not visible to a field_validator.

        Args:
            v: Wallet seed value, or None

        Returns:
            Validated seed phrase, or None

        Raises:
            ValueError: If a seed is present but malformed
        """
        # Absent seed is allowed; check_wallet_custody enforces when required.
        if v is None or not v.strip():
            return None

        # Check for placeholders
        if v.startswith("your_") or v.endswith("_here"):
            raise ValueError(
                "wallet_seed must be a real BIP39 seed phrase, not a placeholder"
            )

        # Basic validation: should be 12-24 words
        word_count = len(v.strip().split())
        if word_count not in (12, 15, 18, 21, 24):
            raise ValueError(
                f"Invalid BIP39 seed phrase: found {word_count} words, "
                f"expected 12, 15, 18, 21, or 24 words"
            )

        return v.strip()

    @field_validator("supported_protocols")
    @classmethod
    def validate_supported_protocols(cls, v: str) -> str:
        """Fail closed: only protocols with a working executor path are allowed."""
        names = [p.strip() for p in v.split(",") if p.strip()]
        if not names:
            raise ValueError("SUPPORTED_PROTOCOLS must name at least one protocol")
        unknown = [n for n in names if n not in EXECUTABLE_PROTOCOLS]
        if unknown:
            raise ValueError(
                f"Unsupported protocol(s) {unknown}; allowed: {sorted(EXECUTABLE_PROTOCOLS)}"
            )
        return ",".join(names)

    @property
    def supported_protocols_list(self) -> List[str]:
        """SUPPORTED_PROTOCOLS as a list (already validated)."""
        return [p for p in self.supported_protocols.split(",") if p]

    @field_validator("network")
    @classmethod
    def validate_network_id(cls, v: str) -> str:
        """Validate network ID against supported networks.

        Args:
            v: Network ID value

        Returns:
            Validated network ID

        Raises:
            ValueError: If network is not supported
        """
        if not validate_network(v):
            supported = ", ".join(get_supported_networks())
            raise ValueError(
                f"Unsupported network: {v}. "
                f"Supported networks: {supported}"
            )
        return v

    @field_validator("chainlink_price_network")
    @classmethod
    def validate_price_network_id(cls, v: str) -> str:
        """Validate Chainlink price network against supported networks.

        Args:
            v: Price network ID value

        Returns:
            Validated network ID

        Raises:
            ValueError: If network is not supported
        """
        if not validate_network(v):
            supported = ", ".join(get_supported_networks())
            raise ValueError(
                f"Unsupported chainlink_price_network: {v}. "
                f"Supported networks: {supported}"
            )
        return v

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, v: str) -> str:
        """Validate environment value.

        Args:
            v: Environment value

        Returns:
            Validated value

        Raises:
            ValueError: If environment is invalid
        """
        allowed = {"development", "staging", "production"}
        if v not in allowed:
            raise ValueError(f"environment must be one of {allowed}")
        return v

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level value.

        Args:
            v: Log level value

        Returns:
            Validated value (uppercase)

        Raises:
            ValueError: If log level is invalid
        """
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        v_upper = v.upper()
        if v_upper not in allowed:
            raise ValueError(f"log_level must be one of {allowed}")
        return v_upper

    @field_validator("wallet_tier")
    @classmethod
    def validate_wallet_tier(cls, v: str) -> str:
        """Validate wallet tier value.

        Args:
            v: Wallet tier value

        Returns:
            Validated value (lowercase)

        Raises:
            ValueError: If tier is invalid
        """
        allowed = {"hot", "warm", "cold"}
        v_lower = v.lower()
        if v_lower not in allowed:
            raise ValueError(
                f"wallet_tier must be one of {allowed}. "
                f"Hot wallet is recommended for autonomous VPS operation."
            )
        return v_lower

    @field_validator("dry_run_mode")
    @classmethod
    def validate_dry_run_mode(cls, v: bool, info) -> bool:
        """Validate dry-run mode and warn if disabled in non-production.

        Args:
            v: Dry-run mode value
            info: Validation info

        Returns:
            Validated value
        """
        environment = info.data.get("environment", "development")

        if environment != "production" and not v:
            print("⚠️  WARNING: Dry-run mode is DISABLED in non-production environment!")
            print("⚠️  Real transactions will be executed. This may use real funds.")
            print("⚠️  Set DRY_RUN_MODE=true in .env to enable safe mode.")

        if v:
            print("🔒 Dry-run mode ENABLED - All transactions will be simulated")

        return v

    @model_validator(mode="after")
    def check_wallet_custody(self) -> "Settings":
        """Enforce that the selected custody mode has what it needs.

        A seed is required only for local custody. Requiring one unconditionally
        would force CDP MPC operators to keep key material on the box, defeating
        the entire point of TEE custody.

        Returns:
            The validated settings instance.

        Raises:
            ValueError: If local custody is selected without a usable seed.
        """
        if self.use_local_wallet:
            if not self.wallet_seed:
                raise ValueError(
                    "wallet_seed is required when use_local_wallet is True. "
                    "Either set WALLET_SEED, or set USE_LOCAL_WALLET=false to "
                    "use CDP MPC custody (which needs no local seed)."
                )
        elif self.wallet_seed:
            # Not fatal, but the whole point of MPC custody is that no seed
            # exists on this machine.
            print(
                "⚠️  WALLET_SEED is set but USE_LOCAL_WALLET=false. The seed is "
                "unused in CDP MPC mode -- remove it so no key material sits in "
                "this environment."
            )

        return self

    @field_validator("premium_rpc_enabled")
    @classmethod
    def validate_premium_rpc(cls, v: bool, info) -> bool:
        """Validate premium RPC configuration.

        Args:
            v: Premium RPC enabled value
            info: Validation info

        Returns:
            Validated value

        Raises:
            ValueError: If premium RPC enabled but no API key provided
        """
        if v:
            alchemy_key = info.data.get("alchemy_api_key")
            if not alchemy_key:
                raise ValueError(
                    "premium_rpc_enabled=true requires alchemy_api_key to be set. "
                    "Either provide an Alchemy API key or set premium_rpc_enabled=false."
                )
            print("🚀 Premium RPC enabled with Alchemy")

        return v

    def is_production(self) -> bool:
        """Check if running in production environment.

        Returns:
            True if production, False otherwise
        """
        return self.environment == "production"

    def is_development(self) -> bool:
        """Check if running in development environment.

        Returns:
            True if development, False otherwise
        """
        return self.environment == "development"


# Global settings instance
_settings: Optional[Settings] = None


def get_settings() -> Settings:
    """Get the global settings instance.

    Lazy loads settings on first access.

    Returns:
        Settings instance
    """
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reload_settings() -> Settings:
    """Reload settings from environment.

    Useful for testing or configuration changes.

    Returns:
        New settings instance
    """
    global _settings
    _settings = Settings()
    return _settings

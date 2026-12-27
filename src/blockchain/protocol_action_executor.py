"""Protocol-specific transaction execution without modifying BaseProtocol.

This module handles transaction execution for DeFi protocols (withdraw, deposit, approve)
while keeping transaction logic separate from read-only protocol implementations.

Phase 4 Sprint 3: Aave V3, Moonwell, and Morpho support. "Morpho" is the
allowlisted MetaMorpho (ERC-4626) vault from src/protocols/morpho_vault.py.
"""

import asyncio
from typing import Any, Dict, List, Optional, Tuple
from decimal import Decimal
from eth_typing import ChecksumAddress, HexStr
from web3 import Web3
from web3.logs import DISCARD
from src.blockchain.wallet import WalletManager
from src.protocols.aave import AAVE_POOL_ABI
from src.protocols.morpho_vault import (
    DEFAULT_MAX_FEE,
    DEFAULT_MIN_TIMELOCK_SECONDS,
    METAMORPHO_ABI,
    VaultSpec,
    get_vault_spec,
    verify_vault_config,
)
from src.protocols.morpho_vault_guard import VaultGuardStore
from src.security.audit import AuditLogger, AuditEventType, AuditSeverity
from src.utils.logger import get_logger
from src.utils.web3_provider import get_web3
from src.utils.config import get_settings

logger = get_logger(__name__)


# Aave V3 Pool contract addresses
AAVE_V3_POOL_ADDRESSES = {
    "base-mainnet": "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5",
    "base-sepolia": "0x07eA79F68B2B3df564D0A34F8e19D9B1e339814b",  # Aave V3 testnet
}

# Moonwell contract addresses (Compound V2 fork)
MOONWELL_COMPTROLLER_ADDRESSES = {
    "base-mainnet": "0xfBb21d0380beE3312B33c4353c8936a0F13EF26C",
    "base-sepolia": "0xfBb21d0380beE3312B33c4353c8936a0F13EF26C",  # Using mainnet for testing
}

# Moonwell mToken addresses (similar to cTokens)
MOONWELL_MTOKEN_ADDRESSES = {
    "base-mainnet": {
        "USDC": "0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22",  # mUSDC
        "WETH": "0x628ff693426583D9a7FB391E54366292F509D457",  # mWETH
    },
    "base-sepolia": {
        "USDC": "0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22",  # Using mainnet for testing
        "WETH": "0x628ff693426583D9a7FB391E54366292F509D457",  # Using mainnet for testing
    },
}

# Aave V3 Pool ABI for transactions
AAVE_V3_POOL_TRANSACTION_ABI = [
    # supply(address asset, uint256 amount, address onBehalfOf, uint16 referralCode)
    {
        "inputs": [
            {"internalType": "address", "name": "asset", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"},
            {"internalType": "address", "name": "onBehalfOf", "type": "address"},
            {"internalType": "uint16", "name": "referralCode", "type": "uint16"},
        ],
        "name": "supply",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # withdraw(address asset, uint256 amount, address to)
    {
        "inputs": [
            {"internalType": "address", "name": "asset", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"},
            {"internalType": "address", "name": "to", "type": "address"},
        ],
        "name": "withdraw",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "address", "name": "reserve", "type": "address"},
            {"indexed": True, "internalType": "address", "name": "user", "type": "address"},
            {"indexed": True, "internalType": "address", "name": "to", "type": "address"},
            {"indexed": False, "internalType": "uint256", "name": "amount", "type": "uint256"},
        ],
        "name": "Withdraw",
        "type": "event",
    },
]

# Aave's "withdraw my whole balance" amount: leaves no accrued-interest dust.
AAVE_WITHDRAW_ALL = 2**256 - 1

# Moonwell mToken ABI (Compound V2 style)
MOONWELL_MTOKEN_ABI = [
    # mint(uint256 mintAmount) - deposit underlying token
    {
        "inputs": [{"internalType": "uint256", "name": "mintAmount", "type": "uint256"}],
        "name": "mint",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # redeem(uint256 redeemTokens) - withdraw by mToken amount
    {
        "inputs": [{"internalType": "uint256", "name": "redeemTokens", "type": "uint256"}],
        "name": "redeem",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # redeemUnderlying(uint256 redeemAmount) - withdraw by underlying amount
    {
        "inputs": [{"internalType": "uint256", "name": "redeemAmount", "type": "uint256"}],
        "name": "redeemUnderlying",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "getCash",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    # getAccountSnapshot -> (error code, mToken balance, borrow balance, exchange rate)
    {
        "inputs": [{"internalType": "address", "name": "account", "type": "address"}],
        "name": "getAccountSnapshot",
        "outputs": [
            {"internalType": "uint256", "name": "", "type": "uint256"},
            {"internalType": "uint256", "name": "", "type": "uint256"},
            {"internalType": "uint256", "name": "", "type": "uint256"},
            {"internalType": "uint256", "name": "", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": False, "internalType": "address", "name": "minter", "type": "address"},
            {"indexed": False, "internalType": "uint256", "name": "mintAmount", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "mintTokens", "type": "uint256"},
        ],
        "name": "Mint",
        "type": "event",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": False, "internalType": "address", "name": "redeemer", "type": "address"},
            {"indexed": False, "internalType": "uint256", "name": "redeemAmount", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "redeemTokens", "type": "uint256"},
        ],
        "name": "Redeem",
        "type": "event",
    },
]

# Compound V2 mToken error codes. These calls do NOT revert on failure: they
# return a code and the transaction still confirms with receipt status 1.
MTOKEN_ERROR_NAMES = {
    3: "comptroller rejection",
    9: "math error",
    10: "market not fresh",
    12: "insufficient allowance",
    13: "insufficient balance",
    14: "insufficient cash",
}

# mint/redeem function -> (event proving it happened, its account and amount args)
_MTOKEN_EVENTS = {
    "mint": ("Mint", "minter", "mintAmount"),
    "redeem": ("Redeem", "redeemer", "redeemAmount"),
    "redeemUnderlying": ("Redeem", "redeemer", "redeemAmount"),
}

# Interest accrues between reading the position and the redeem executing, so a
# full redeem needs slightly more cash than the position read a moment ago.
MTOKEN_FULL_REDEEM_CASH_MARGIN = Decimal("1.0001")
AAVE_FULL_EXIT_CASH_MARGIN = Decimal("1.0001")

# ERC20 ABI for approve and balance checks
ERC20_ABI = [
    {
        "inputs": [
            {"internalType": "address", "name": "spender", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"},
        ],
        "name": "approve",
        "outputs": [{"internalType": "bool", "name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"internalType": "address", "name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "decimals",
        "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}],
        "stateMutability": "view",
        "type": "function",
    },
]

ALLOWANCE_ABI = {
    "inputs": [
        {"internalType": "address", "name": "owner", "type": "address"},
        {"internalType": "address", "name": "spender", "type": "address"},
    ],
    "name": "allowance",
    "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
    "stateMutability": "view",
    "type": "function",
}

# A Morpho vault or Aave withdraw within this much of the whole position takes
# everything instead (no stranded dust; a tracked amount that lags accrued interest
# or slightly overstates the balance cannot revert).
VAULT_FULL_EXIT_DUST_ABS = Decimal("0.01")
VAULT_FULL_EXIT_DUST_REL = Decimal("0.001")

# Token addresses on Base networks
TOKEN_ADDRESSES = {
    "base-mainnet": {
        "USDC": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "USDbC": "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA",
        "WETH": "0x4200000000000000000000000000000000000006",
        "DAI": "0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb",
    },
    "base-sepolia": {
        "USDC": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",  # Testnet USDC
        "WETH": "0x4200000000000000000000000000000000000006",  # WETH on Base
    },
}


class ProtocolActionExecutor:
    """Executes protocol-specific transactions WITHOUT modifying BaseProtocol.

    This class handles transaction execution for DeFi protocols while keeping
    the transaction logic separate from the read-only protocol implementations.

    Phase 4 Sprint 1: Only Aave V3 is supported.
    Phase 5+: Will add Morpho, Moonwell, Aerodrome support.

    Attributes:
        wallet: WalletManager instance for transaction signing
        config: Configuration dictionary
        network: Network identifier (base-mainnet or base-sepolia)
        dry_run_mode: If True, simulates transactions without execution
        audit_logger: Audit logging instance
        w3: Web3 instance for contract interactions
    """

    def __init__(self, wallet_manager: WalletManager, config: Dict[str, Any]) -> None:
        """Initialize the protocol action executor.

        Args:
            wallet_manager: WalletManager instance
            config: Configuration dictionary
        """
        self.wallet = wallet_manager
        self.config = config
        self.network = config.get("network", "base-sepolia")
        self.dry_run_mode = config.get("dry_run_mode", True)
        self.audit_logger = AuditLogger()

        # Get Web3 instance with premium RPC support
        settings = get_settings()
        self.w3 = get_web3(self.network, config=settings)

        # Initialize contract instances
        self.aave_pool_address = AAVE_V3_POOL_ADDRESSES.get(self.network)
        if self.aave_pool_address:
            self.aave_pool = self.w3.eth.contract(
                address=self.aave_pool_address,
                abi=AAVE_V3_POOL_TRANSACTION_ABI,
            )
        else:
            self.aave_pool = None
            logger.warning(f"Aave V3 Pool address not configured for {self.network}")

        logger.info(
            f"ProtocolActionExecutor initialized for {self.network} "
            f"(dry_run={self.dry_run_mode})"
        )

    def _get_token_address(self, token: str) -> str:
        """Get token contract address for current network.

        Args:
            token: Token symbol (e.g., "USDC", "WETH")

        Returns:
            Token contract address

        Raises:
            ValueError: If token not found for network
        """
        network_tokens = TOKEN_ADDRESSES.get(self.network, {})
        if token not in network_tokens:
            raise ValueError(
                f"Token {token} not configured for {self.network}. "
                f"Available tokens: {list(network_tokens.keys())}"
            )
        return network_tokens[token]

    async def execute_approve(
        self,
        token: str,
        spender: str,
        amount: Decimal,
    ) -> Dict[str, Any]:
        """Execute ERC20 token approval (protocol-agnostic).

        Args:
            token: Token symbol (e.g., "USDC")
            spender: Spender address (protocol contract)
            amount: Amount to approve

        Returns:
            Transaction receipt with hash, gas_used, etc.

        Raises:
            ValueError: If token not found or approval fails
        """
        token_address = self._get_token_address(token)

        logger.info(f"Approving {amount} {token} for spender {spender[:8]}...")

        # Create ERC20 contract instance
        token_contract = self.w3.eth.contract(
            address=token_address,
            abi=ERC20_ABI,
        )

        # Get token decimals
        decimals = token_contract.functions.decimals().call()
        amount_wei = int(amount * Decimal(10**decimals))

        # Build approval transaction
        wallet_address = await self.wallet.get_address()
        tx_data = token_contract.functions.approve(
            spender, amount_wei
        ).build_transaction({
            "from": wallet_address,
            "nonce": self.w3.eth.get_transaction_count(wallet_address),
        })

        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would approve {amount} {token} for {spender[:8]}")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_approve_{token}",
                "gas_used": 50000,
                "dry_run": True,
            }

        # Execute transaction via WalletManager
        tx_hash = await self.wallet.send_transaction(
            to=token_address,
            data=tx_data["data"],
            value=Decimal("0"),
        )

        # Wait for confirmation
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

        result = {
            "success": receipt["status"] == 1,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "block_number": receipt["blockNumber"],
        }

        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO,
            f"Approved {amount} {token} for {spender}",
            metadata={
                "token": token,
                "spender": spender,
                "amount": str(amount),
                "tx_hash": tx_hash,
            },
        )

        logger.info(f"✅ Approval successful: {tx_hash}")
        return result

    async def execute_withdraw(
        self,
        protocol_name: str,
        token: str,
        amount: Decimal,
        emergency: bool = False,
    ) -> Dict[str, Any]:
        """Execute protocol-specific withdrawal.

        Args:
            protocol_name: Protocol name (e.g., "Aave V3", "Moonwell", "Morpho")
            token: Token symbol to withdraw
            amount: Amount to withdraw
            emergency: Morpho only. Withdraw as much as the vault's liquidity
                allows (partial, or no tx at all) instead of refusing when
                liquidity is short. Used solely by the bad-debt auto-exit.

        Returns:
            Transaction receipt

        Raises:
            NotImplementedError: If protocol not supported
            ValueError: If withdrawal fails
        """
        if emergency and protocol_name != "Morpho":
            raise ValueError(f"Emergency withdraw is only defined for Morpho, not {protocol_name}")
        if protocol_name == "Aave V3":
            return await self._withdraw_aave_v3(token, amount)
        elif protocol_name == "Moonwell":
            return await self._withdraw_moonwell(token, amount)
        elif protocol_name == "Morpho":
            if emergency:
                with self.wallet.urgent_fees():
                    return await self._withdraw_morpho_vault(token, amount, emergency=True)
            return await self._withdraw_morpho_vault(token, amount)
        else:
            raise NotImplementedError(
                f"Transaction execution not yet supported for {protocol_name}. "
                f"Supported protocols: Aave V3, Moonwell, Morpho"
            )

    async def exit_position(
        self, protocol_name: str, token: str, min_amount: Decimal
    ) -> Dict[str, Any]:
        """Withdraw our whole position to our wallet, or as much as can leave now.

        For leaving a venue that is running dry, so a partial withdrawal beats
        none. Sends nothing (success=False, no tx_hash) when less than
        `min_amount` can leave, unless that is the entire position. Results
        carry `position`, `amount_out` and `remaining`. Bids the exit priority
        fee: the cash left is first come, first served.
        """
        with self.wallet.urgent_fees():
            if protocol_name == "Aave V3":
                return await self._exit_aave_v3(token, min_amount)
            if protocol_name == "Moonwell":
                return await self.redeem_available_moonwell(token, min_amount)
            if protocol_name == "Morpho":
                return await self._exit_morpho_vault(token, min_amount)
        raise NotImplementedError(f"No exit path for {protocol_name}")

    def _plan_aave_exit(
        self, pool: ChecksumAddress, asset: ChecksumAddress, wallet_address: str, min_amount: Decimal
    ) -> Tuple[Dict[str, Any], int, Decimal]:
        """Read chain state and size the withdrawal.

        Returns (state for the result, raw amount to request, token scale). The
        amount is 0 when nothing should be sent, or AAVE_WITHDRAW_ALL.
        """
        reader = self.w3.eth.contract(address=pool, abi=AAVE_POOL_ABI)
        atoken_address = reader.functions.getReserveData(asset).call()[8]
        atoken = self.w3.eth.contract(address=atoken_address, abi=ERC20_ABI)
        underlying = self.w3.eth.contract(address=asset, abi=ERC20_ABI)
        scale = Decimal(10 ** underlying.functions.decimals().call())
        position_raw = int(atoken.functions.balanceOf(wallet_address).call())
        cash_raw = int(underlying.functions.balanceOf(atoken_address).call())
        position = Decimal(position_raw) / scale
        state = {
            "protocol": "Aave V3",
            "action": "withdraw",
            "position": position,
            "amount_out": Decimal(0),
            "remaining": position,
        }
        if position_raw > 0 and cash_raw >= position_raw * AAVE_FULL_EXIT_CASH_MARGIN:
            return state, AAVE_WITHDRAW_ALL, scale
        out_raw = min(position_raw, cash_raw)
        return state, (out_raw if Decimal(out_raw) / scale >= min_amount else 0), scale

    async def _exit_aave_v3(self, token: str, min_amount: Decimal) -> Dict[str, Any]:
        """Withdraw min(position, reserve cash) from Aave V3."""
        if not self.aave_pool or not self.aave_pool_address:
            raise ValueError(f"Aave V3 Pool not configured for {self.network}")
        pool = Web3.to_checksum_address(self.aave_pool_address)
        asset = Web3.to_checksum_address(self._get_token_address(token))
        wallet_address = await self.wallet.get_address()
        state, request_raw, scale = self._plan_aave_exit(
            pool, asset, wallet_address, min_amount
        )
        if request_raw == 0:
            error = "no position, or not enough cash in the reserve"
            return {"success": False, "error": error, **state}

        args = [asset, request_raw, wallet_address]
        # Raises if it would revert (paused reserve, cash gone meanwhile).
        expected_raw = int(self.aave_pool.functions.withdraw(*args).call({"from": wallet_address}))
        if self.dry_run_mode:
            out = Decimal(expected_raw) / scale
            logger.info(f"[DRY RUN] Would withdraw {out} {token} from Aave V3")
            return {
                **state,
                "success": True,
                "tx_hash": f"0xdryrun_exit_aave_{token}",
                "dry_run": True,
                "amount_out": out,
                "remaining": max(state["position"] - out, Decimal(0)),
            }

        tx_hash = await self.wallet.send_transaction(
            to=pool,
            data=self.aave_pool.encode_abi("withdraw", args=args),
            value=Decimal("0"),
        )
        receipt = self.w3.eth.wait_for_transaction_receipt(HexStr(tx_hash))
        out = Decimal(self._aave_withdrawn(receipt, pool, asset, wallet_address)) / scale
        return await self._aave_exit_result(state, token, tx_hash, receipt, out)

    async def _aave_exit_result(
        self, state: Dict[str, Any], token: str, tx_hash: str, receipt: Any, out: Decimal
    ) -> Dict[str, Any]:
        """Success means the pool paid our wallet, not just receipt status 1."""
        success = receipt["status"] == 1 and out > 0
        result = {
            **state,
            "success": success,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "gas_cost_wei": self._receipt_cost_wei(receipt),
            "block_number": receipt["blockNumber"],
        }
        if success:
            result["amount_out"] = out
            result["remaining"] = max(state["position"] - out, Decimal(0))
        else:
            result["error"] = f"Aave V3 withdraw failed (receipt status {receipt['status']})"
        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO if success else AuditSeverity.ERROR,
            f"Aave V3 exit {result['amount_out']} {token}",
            metadata={
                "protocol": "Aave V3",
                "token": token,
                "amount": str(result["amount_out"]),
                "tx_hash": tx_hash,
                "success": success,
            },
        )
        return result

    def _aave_withdrawn(self, receipt: Any, pool: str, asset: str, wallet_address: str) -> int:
        """Underlying the pool paid to our wallet in this receipt (0 if none)."""
        contract: Any = self.aave_pool
        amounts: List[int] = [
            int(e["args"]["amount"])
            for e in contract.events.Withdraw().process_receipt(receipt, errors=DISCARD)
            if e["address"].lower() == pool.lower()
            and e["args"]["reserve"].lower() == asset.lower()
            and e["args"]["to"].lower() == wallet_address.lower()
        ]
        return sum(amounts)

    async def _exit_morpho_vault(self, token: str, min_amount: Decimal) -> Dict[str, Any]:
        """Withdraw min(position, vault liquidity) from the Morpho vault."""
        spec, vault = self._morpho_vault(token)
        wallet_address = await self.wallet.get_address()
        scale = Decimal(10**spec.asset_decimals)
        shares = vault.functions.balanceOf(wallet_address).call()
        position = Decimal(vault.functions.previewRedeem(shares).call()) / scale
        state = {"position": position, "amount_out": Decimal(0), "remaining": position}
        if position == 0:
            return {"success": False, "error": f"no {spec.label} position", **state}
        available = Decimal(vault.functions.maxWithdraw(wallet_address).call()) / scale
        if available < min(min_amount, position):
            return {"success": False, "error": "not enough liquidity in the vault", **state}
        result = await self._withdraw_morpho_vault(token, position, emergency=True)
        if not result["success"]:  # reverted: nothing left the vault
            result = {**result, "amount_out": Decimal(0), "remaining": position}
        return {**result, "position": position}

    async def execute_deposit(
        self,
        protocol_name: str,
        token: str,
        amount: Decimal,
    ) -> Dict[str, Any]:
        """Execute protocol-specific deposit.

        Args:
            protocol_name: Protocol name (e.g., "Aave V3", "Moonwell", "Morpho")
            token: Token symbol to deposit
            amount: Amount to deposit

        Returns:
            Transaction receipt

        Raises:
            NotImplementedError: If protocol not supported
            ValueError: If deposit fails
        """
        if protocol_name == "Aave V3":
            return await self._deposit_aave_v3(token, amount)
        elif protocol_name == "Moonwell":
            return await self._deposit_moonwell(token, amount)
        elif protocol_name == "Morpho":
            return await self._deposit_morpho_vault(token, amount)
        else:
            raise NotImplementedError(
                f"Transaction execution not yet supported for {protocol_name}. "
                f"Supported protocols: Aave V3, Moonwell, Morpho"
            )

    def _aave_withdraw_amount(
        self, asset: str, wallet_address: str, amount_raw: int, decimals: int
    ) -> int:
        """What to ask the pool for: everything, if that is (nearly) the request.

        Positions are tracked in cents, so a full withdrawal is often a fraction
        of a cent above the real balance, which Aave rejects.
        """
        pool = Web3.to_checksum_address(str(self.aave_pool_address))
        reader = self.w3.eth.contract(address=pool, abi=AAVE_POOL_ABI)
        atoken_address = reader.functions.getReserveData(asset).call()[8]
        atoken = self.w3.eth.contract(address=atoken_address, abi=ERC20_ABI)
        position_raw = int(atoken.functions.balanceOf(wallet_address).call())
        dust_raw = max(
            int(VAULT_FULL_EXIT_DUST_ABS * 10**decimals),
            int(position_raw * VAULT_FULL_EXIT_DUST_REL),
        )
        if amount_raw > position_raw + dust_raw:
            raise ValueError(
                f"Aave V3: withdraw {Decimal(amount_raw).scaleb(-decimals)} exceeds "
                f"position {Decimal(position_raw).scaleb(-decimals)}"
            )
        return AAVE_WITHDRAW_ALL if amount_raw >= position_raw - dust_raw else amount_raw

    async def _withdraw_aave_v3(self, token: str, amount: Decimal) -> Dict[str, Any]:
        """Execute Aave V3 withdrawal.

        Args:
            token: Token symbol to withdraw
            amount: Amount to withdraw

        Returns:
            Transaction receipt
        """
        if not self.aave_pool:
            raise ValueError(f"Aave V3 Pool not configured for {self.network}")

        token_address = self._get_token_address(token)
        wallet_address = await self.wallet.get_address()

        logger.info(f"Withdrawing {amount} {token} from Aave V3...")

        # Get token decimals
        token_contract = self.w3.eth.contract(address=token_address, abi=ERC20_ABI)
        decimals = token_contract.functions.decimals().call()
        amount_wei = self._aave_withdraw_amount(
            token_address, wallet_address, int(amount * Decimal(10**decimals)), decimals
        )

        # Build withdraw transaction
        # withdraw(address asset, uint256 amount, address to)
        tx_data = self.aave_pool.functions.withdraw(
            token_address,
            amount_wei,
            wallet_address,  # Withdraw to our wallet
        ).build_transaction({
            "from": wallet_address,
            "nonce": self.w3.eth.get_transaction_count(wallet_address),
        })

        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would withdraw {amount} {token} from Aave V3")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_withdraw_aave_{token}",
                "gas_used": 150000,
                "dry_run": True,
            }

        # Execute transaction
        tx_hash = await self.wallet.send_transaction(
            to=self.aave_pool_address,
            data=tx_data["data"],
            value=Decimal("0"),
        )

        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

        result = {
            "success": receipt["status"] == 1,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "block_number": receipt["blockNumber"],
            "protocol": "Aave V3",
            "action": "withdraw",
        }

        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO,
            f"Withdrew {amount} {token} from Aave V3",
            metadata={
                "protocol": "Aave V3",
                "token": token,
                "amount": str(amount),
                "tx_hash": tx_hash,
            },
        )

        logger.info(f"✅ Withdrawal successful: {tx_hash}")
        return result

    async def _deposit_aave_v3(self, token: str, amount: Decimal) -> Dict[str, Any]:
        """Execute Aave V3 deposit (supply).

        Args:
            token: Token symbol to deposit
            amount: Amount to deposit

        Returns:
            Transaction receipt
        """
        if not self.aave_pool:
            raise ValueError(f"Aave V3 Pool not configured for {self.network}")

        token_address = self._get_token_address(token)
        wallet_address = await self.wallet.get_address()

        logger.info(f"Depositing {amount} {token} to Aave V3...")

        # Extended ERC20 ABI with allowance
        extended_erc20_abi = ERC20_ABI + [{
            "inputs": [
                {"internalType": "address", "name": "owner", "type": "address"},
                {"internalType": "address", "name": "spender", "type": "address"},
            ],
            "name": "allowance",
            "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        }]

        # Get token decimals
        token_contract = self.w3.eth.contract(address=token_address, abi=extended_erc20_abi)
        decimals = token_contract.functions.decimals().call()
        amount_wei = int(amount * Decimal(10**decimals))

        # Check current allowance
        current_allowance = token_contract.functions.allowance(
            wallet_address, self.aave_pool_address
        ).call()

        logger.info(f"Current allowance: {current_allowance}, needed: {amount_wei}")

        if current_allowance < amount_wei:
            # Approve max uint256 to avoid repeated approvals
            logger.info(f"Approving Aave V3 Pool to spend {token} (max approval)...")

            # Build approval transaction directly with max uint256
            max_uint256 = 2**256 - 1
            approve_tx_data = token_contract.functions.approve(
                self.aave_pool_address, max_uint256
            ).build_transaction({
                "from": wallet_address,
                "nonce": self.w3.eth.get_transaction_count(wallet_address),
            })

            if not self.dry_run_mode:
                # Execute approval
                approve_tx_hash = await self.wallet.send_transaction(
                    to=token_address,
                    data=approve_tx_data["data"],
                    value=Decimal("0"),
                )
                approve_receipt = self.w3.eth.wait_for_transaction_receipt(approve_tx_hash)

                if approve_receipt["status"] != 1:
                    return {
                        "success": False,
                        "error": "Approval transaction failed",
                        "tx_hash": approve_tx_hash,
                    }
                logger.info(f"✅ Approval complete: {approve_tx_hash}")
            else:
                logger.info(f"[DRY RUN] Would approve {token} for Aave V3 Pool")

        # Build supply transaction - get fresh nonce after approval
        # supply(address asset, uint256 amount, address onBehalfOf, uint16 referralCode)
        tx_data = self.aave_pool.functions.supply(
            token_address,
            amount_wei,
            wallet_address,  # Deposit on behalf of our wallet
            0,  # No referral code
        ).build_transaction({
            "from": wallet_address,
            "nonce": self.w3.eth.get_transaction_count(wallet_address),
        })

        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would deposit {amount} {token} to Aave V3")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_deposit_aave_{token}",
                "gas_used": 120000,
                "dry_run": True,
            }

        # Execute transaction
        tx_hash = await self.wallet.send_transaction(
            to=self.aave_pool_address,
            data=tx_data["data"],
            value=Decimal("0"),
        )

        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

        result = {
            "success": receipt["status"] == 1,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "block_number": receipt["blockNumber"],
            "protocol": "Aave V3",
            "action": "deposit",
        }

        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO,
            f"Deposited {amount} {token} to Aave V3",
            metadata={
                "protocol": "Aave V3",
                "token": token,
                "amount": str(amount),
                "tx_hash": tx_hash,
            },
        )

        logger.info(f"✅ Deposit successful: {tx_hash}")
        return result

    async def get_token_balance(self, token: str, address: Optional[str] = None) -> Decimal:
        """Get token balance for an address.

        Args:
            token: Token symbol
            address: Address to check (defaults to wallet address)

        Returns:
            Token balance as Decimal
        """
        if address is None:
            address = await self.wallet.get_address()

        token_address = self._get_token_address(token)
        token_contract = self.w3.eth.contract(address=token_address, abi=ERC20_ABI)

        balance_wei = token_contract.functions.balanceOf(address).call()
        decimals = token_contract.functions.decimals().call()

        balance = Decimal(balance_wei) / Decimal(10**decimals)
        return balance

    # ================================================================
    # MOONWELL PROTOCOL METHODS
    # ================================================================

    async def _deposit_moonwell(self, token: str, amount: Decimal) -> Dict[str, Any]:
        """Execute Moonwell deposit (Compound V2 style).

        Args:
            token: Token symbol to deposit
            amount: Amount to deposit

        Returns:
            Transaction receipt
        """
        logger.info(f"Depositing {amount} {token} to Moonwell...")

        # Get mToken address
        mtoken_addresses = MOONWELL_MTOKEN_ADDRESSES.get(self.network, {})
        mtoken_address = mtoken_addresses.get(token)

        if not mtoken_address:
            raise ValueError(f"Moonwell mToken not configured for {token} on {self.network}")

        token_address = self._get_token_address(token)
        wallet_address = await self.wallet.get_address()

        # Get token decimals and convert amount
        # Extended ERC20 ABI with allowance
        extended_erc20_abi = ERC20_ABI + [{
            "inputs": [
                {"internalType": "address", "name": "owner", "type": "address"},
                {"internalType": "address", "name": "spender", "type": "address"},
            ],
            "name": "allowance",
            "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        }]

        token_contract = self.w3.eth.contract(address=token_address, abi=extended_erc20_abi)
        decimals = token_contract.functions.decimals().call()
        amount_wei = int(amount * Decimal(10**decimals))

        # Check current allowance
        current_allowance = token_contract.functions.allowance(
            wallet_address, mtoken_address
        ).call()

        logger.info(f"Current allowance: {current_allowance}, needed: {amount_wei}")

        approved_now = current_allowance < amount_wei
        if approved_now:
            # Approve max uint256 to avoid repeated approvals
            logger.info(f"Approving Moonwell mToken to spend {token} (max approval)...")

            # Build approval transaction directly with max uint256
            max_uint256 = 2**256 - 1
            approve_tx_data = token_contract.functions.approve(
                mtoken_address, max_uint256
            ).build_transaction({
                "from": wallet_address,
                "nonce": self.w3.eth.get_transaction_count(wallet_address),
            })

            if not self.dry_run_mode:
                # Execute approval
                approve_tx_hash = await self.wallet.send_transaction(
                    to=token_address,
                    data=approve_tx_data["data"],
                    value=Decimal("0"),
                )
                approve_receipt = self.w3.eth.wait_for_transaction_receipt(approve_tx_hash)

                if approve_receipt["status"] != 1:
                    return {
                        "success": False,
                        "error": "Approval transaction failed",
                        "tx_hash": approve_tx_hash,
                    }
                logger.info(f"✅ Approval complete: {approve_tx_hash}")
            else:
                logger.info(f"[DRY RUN] Would approve {token} for Moonwell mToken")

        # Create mToken contract instance
        mtoken_contract = self.w3.eth.contract(address=mtoken_address, abi=MOONWELL_MTOKEN_ABI)

        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would deposit {amount} {token} to Moonwell")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_deposit_moonwell_{token}",
                "gas_used": 200000,
                "dry_run": True,
            }

        # A just-mined approval may not be visible on every load-balanced RPC
        # replica yet, so give the pre-send simulation a few tries.
        result = await self._execute_mtoken_call(
            mtoken_contract,
            "mint",
            amount_wei,
            token,
            decimals,
            wallet_address,
            simulate_attempts=3 if approved_now else 1,
        )
        return {**result, "action": "deposit"}

    def _moonwell_market(self, token: str) -> Tuple[Any, int]:
        """The mToken contract and underlying decimals for a token."""
        mtoken_address = MOONWELL_MTOKEN_ADDRESSES.get(self.network, {}).get(token)
        if not mtoken_address:
            raise ValueError(f"Moonwell mToken not configured for {token} on {self.network}")
        token_contract = self.w3.eth.contract(
            address=self._get_token_address(token), abi=ERC20_ABI
        )
        decimals = token_contract.functions.decimals().call()
        return self.w3.eth.contract(address=mtoken_address, abi=MOONWELL_MTOKEN_ABI), decimals

    async def _withdraw_moonwell(self, token: str, amount: Decimal) -> Dict[str, Any]:
        """Withdraw an exact underlying amount from Moonwell (Compound V2 style).

        Returns success=False with no transaction when the market would refuse
        (e.g. code 14, insufficient cash).
        """
        mtoken, decimals = self._moonwell_market(token)
        wallet_address = await self.wallet.get_address()
        amount_raw = int(amount * Decimal(10**decimals))
        if amount_raw <= 0:
            raise ValueError(f"Invalid Moonwell withdraw amount: {amount}")
        logger.info(f"Withdrawing {amount} {token} from Moonwell...")
        result = await self._execute_mtoken_call(
            mtoken, "redeemUnderlying", amount_raw, token, decimals, wallet_address
        )
        return {**result, "action": "withdraw"}

    async def redeem_available_moonwell(self, token: str, min_amount: Decimal) -> Dict[str, Any]:
        """Redeem min(position, market cash), for markets short of cash.

        Redeems every mToken when cash covers the whole position, otherwise
        exactly the cash available. Sends nothing (success=False) when less
        than `min_amount` can be redeemed, unless that is the entire position.
        Results carry `position`, `cash`, `amount_out` and `remaining`.
        """
        mtoken, decimals = self._moonwell_market(token)
        wallet_address = await self.wallet.get_address()
        scale = Decimal(10**decimals)
        code, mtokens, _, rate = mtoken.functions.getAccountSnapshot(wallet_address).call()
        if code != 0:
            raise ValueError(f"Moonwell getAccountSnapshot failed: {self._mtoken_error(code)}")
        position_raw = mtokens * rate // 10**18
        cash_raw = mtoken.functions.getCash().call()
        state = {
            "position": Decimal(position_raw) / scale,
            "cash": Decimal(cash_raw) / scale,
            "amount_out": Decimal(0),
            "remaining": Decimal(position_raw) / scale,
            "action": "withdraw",
        }
        if position_raw == 0:
            return {"success": False, "error": "no Moonwell position", **state}

        full = Decimal(cash_raw) >= position_raw * MTOKEN_FULL_REDEEM_CASH_MARGIN
        out_raw = position_raw if full else min(position_raw, cash_raw)
        if out_raw == 0 or (not full and Decimal(out_raw) / scale < min_amount):
            return {"success": False, "error": "not enough market cash", **state}

        fn_name, arg = ("redeem", mtokens) if full else ("redeemUnderlying", out_raw)
        result = await self._execute_mtoken_call(
            mtoken, fn_name, arg, token, decimals, wallet_address
        )
        if result.get("dry_run"):
            result["amount_out"] = Decimal(out_raw) / scale
        if result["success"]:
            state["amount_out"] = result["amount_out"]
            state["remaining"] = (
                Decimal(0) if full else max(state["position"] - result["amount_out"], Decimal(0))
            )
        return {**result, **state}

    @staticmethod
    def _mtoken_error(code: int) -> str:
        return f"code {code} ({MTOKEN_ERROR_NAMES.get(code, 'unknown error')})"

    async def _simulate_mtoken_call(self, fn: Any, wallet_address: str, attempts: int) -> int:
        """Error code the call would return now. Raises if it would revert."""
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            try:
                code = int(fn.call({"from": wallet_address}))
                if code == 0 or last:
                    return code
            except Exception:
                if last:
                    raise
            await asyncio.sleep(2)
        raise ValueError("simulate attempts must be at least 1")

    async def _execute_mtoken_call(
        self,
        mtoken: Any,
        fn_name: str,
        arg: int,
        token: str,
        decimals: int,
        wallet_address: str,
        simulate_attempts: int = 1,
    ) -> Dict[str, Any]:
        """Simulate, send and verify a mint/redeem on a Moonwell mToken.

        mToken calls report failure by returning a code, not by reverting, so
        receipt status 1 proves nothing. Success here means the market emitted
        the matching Mint/Redeem event for our wallet, and `amount_out` is the
        amount in that event.
        """
        fn = getattr(mtoken.functions, fn_name)(arg)
        code = await self._simulate_mtoken_call(fn, wallet_address, simulate_attempts)
        base = {"protocol": "Moonwell", "amount_out": Decimal(0)}
        if code != 0:
            error = f"Moonwell {fn_name} would fail: {self._mtoken_error(code)}"
            logger.warning(f"{error}; nothing sent")
            return {**base, "success": False, "error": error, "error_code": code}

        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would {fn_name} {arg} raw {token} on Moonwell")
            return {
                **base,
                "success": True,
                "tx_hash": f"0xdryrun_{fn_name}_moonwell_{token}",
                "gas_used": 250000,
                "dry_run": True,
            }

        tx_hash = await self.wallet.send_transaction(
            to=mtoken.address, data=mtoken.encode_abi(fn_name, args=[arg]), value=Decimal("0")
        )
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)
        moved_raw = self._mtoken_event_amount(mtoken, fn_name, receipt, wallet_address)
        success = receipt["status"] == 1 and moved_raw > 0
        amount = Decimal(moved_raw) / Decimal(10**decimals)
        result = {
            **base,
            "success": success,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "gas_cost_wei": self._receipt_cost_wei(receipt),
            "block_number": receipt["blockNumber"],
            "amount_out": amount,
        }
        if success:
            logger.info(f"✅ Moonwell {fn_name}: {amount} {token} ({tx_hash})")
        else:
            result["error"] = (
                f"Moonwell {fn_name} moved no funds (receipt status {receipt['status']}, "
                f"no {_MTOKEN_EVENTS[fn_name][0]} event)"
            )
            logger.error(f"❌ {result['error']}: {tx_hash}")
        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO if success else AuditSeverity.ERROR,
            f"Moonwell {fn_name} {amount} {token}",
            metadata={
                "protocol": "Moonwell",
                "token": token,
                "amount": str(amount),
                "tx_hash": tx_hash,
                "success": success,
            },
        )
        return result

    @staticmethod
    def _mtoken_event_amount(
        mtoken: Any, fn_name: str, receipt: Any, wallet_address: str
    ) -> int:
        """Underlying moved for our wallet, from the market's own event (0 if none)."""
        event_name, account_arg, amount_arg = _MTOKEN_EVENTS[fn_name]
        events = getattr(mtoken.events, event_name)().process_receipt(receipt, errors=DISCARD)
        return sum(
            int(e["args"][amount_arg])
            for e in events
            if e["address"].lower() == mtoken.address.lower()
            and e["args"][account_arg].lower() == wallet_address.lower()
        )

    @staticmethod
    def _receipt_cost_wei(receipt: Any) -> int:
        """Total fee paid: L2 execution plus the L1 data fee, where reported."""
        l1_fee = receipt.get("l1Fee") or 0
        if isinstance(l1_fee, str):
            l1_fee = int(l1_fee, 16)
        return int(receipt["gasUsed"]) * int(receipt.get("effectiveGasPrice") or 0) + int(l1_fee)

    # ================================================================
    # MORPHO VAULT (METAMORPHO / ERC-4626) METHODS
    # ================================================================

    def _morpho_vault(self, token: str) -> Tuple[VaultSpec, Any]:
        """Resolve the allowlisted vault for a token and its contract."""
        spec = get_vault_spec(token, self.network)
        vault = self.w3.eth.contract(
            address=Web3.to_checksum_address(spec.address), abi=METAMORPHO_ABI
        )
        return spec, vault

    async def _send_vault_tx(
        self, to: str, fn: Any, wallet_address: str
    ) -> Tuple[str, Any]:
        """Build, send and wait for a contract call; returns (hash, receipt)."""
        tx_data = fn.build_transaction({
            "from": wallet_address,
            "nonce": self.w3.eth.get_transaction_count(wallet_address),
        })
        tx_hash = await self.wallet.send_transaction(
            to=to, data=tx_data["data"], value=Decimal("0")
        )
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)
        return tx_hash, receipt

    async def _approve_vault_exact(
        self, spec: VaultSpec, amount_raw: int, wallet_address: str
    ) -> Optional[Dict[str, Any]]:
        """Approve exactly `amount_raw` of the asset to the vault if needed.

        Deliberately not a max-uint approval: a vault is a curator-governed
        contract, so it never holds a standing allowance beyond this deposit.
        Returns a failure result dict, or None on success / no-op.
        """
        token_contract = self.w3.eth.contract(
            address=Web3.to_checksum_address(spec.asset), abi=ERC20_ABI + [ALLOWANCE_ABI]
        )
        allowance = token_contract.functions.allowance(wallet_address, spec.address).call()
        if allowance >= amount_raw:
            return None
        tx_hash, receipt = await self._send_vault_tx(
            spec.asset,
            token_contract.functions.approve(spec.address, amount_raw),
            wallet_address,
        )
        if receipt["status"] != 1:
            return {"success": False, "error": "Approval transaction failed", "tx_hash": tx_hash}
        logger.info(f"✅ Approved {amount_raw} raw {spec.token} to {spec.label}: {tx_hash}")
        return None

    async def _deposit_morpho_vault(self, token: str, amount: Decimal) -> Dict[str, Any]:
        """Deposit into the allowlisted Morpho vault (ERC-4626 deposit).

        Re-verifies the pinned vault config and the persisted share-price
        latch first (defense in depth: the scan already did, but state may
        have changed since, and a latched trip must block even a deposit the
        scan never vetted) and refuses amounts above maxDeposit (supply caps
        full).
        """
        spec, vault = self._morpho_vault(token)
        wallet_address = await self.wallet.get_address()
        amount_raw = int(amount * Decimal(10**spec.asset_decimals))
        if amount_raw <= 0:
            raise ValueError(f"Invalid Morpho vault deposit amount: {amount}")

        snapshot = verify_vault_config(
            self.w3,
            spec,
            int(self.config.get("morpho_vault_min_timelock_seconds", DEFAULT_MIN_TIMELOCK_SECONDS)),
            Decimal(str(self.config.get("morpho_vault_max_fee", DEFAULT_MAX_FEE))),
        )
        VaultGuardStore(self.config.get("morpho_vault_guard_state_file")).check_share_price(
            spec.address, spec.label, snapshot.share_price
        )
        max_deposit = vault.functions.maxDeposit(wallet_address).call()
        if amount_raw > max_deposit:
            raise ValueError(
                f"{spec.label}: deposit {amount} {token} exceeds maxDeposit "
                f"({Decimal(max_deposit) / Decimal(10**spec.asset_decimals)})"
            )

        logger.info(f"Depositing {amount} {token} to Morpho vault {spec.label}...")
        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would deposit {amount} {token} to {spec.label}")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_deposit_morpho_{token}",
                "gas_used": 300000,
                "dry_run": True,
            }

        failure = await self._approve_vault_exact(spec, amount_raw, wallet_address)
        if failure:
            return failure
        tx_hash, receipt = await self._send_vault_tx(
            spec.address, vault.functions.deposit(amount_raw, wallet_address), wallet_address
        )
        return await self._vault_result("deposit", spec, token, amount, tx_hash, receipt)

    @staticmethod
    def _plan_vault_withdraw(
        position_raw: int, amount_raw: int, max_withdraw: int, emergency: bool, scale: Decimal
    ) -> Tuple[str, int]:
        """Pick (mode, assets_out_raw) for a vault withdraw.

        mode is "redeem" (every share), "withdraw" (exact assets) or, in
        emergency mode only, "none" (no liquidity at all: send nothing).
        """
        dust_raw = max(int(VAULT_FULL_EXIT_DUST_ABS * scale), int(position_raw * VAULT_FULL_EXIT_DUST_REL))
        full_exit = amount_raw >= position_raw - dust_raw
        expected_raw = position_raw if full_exit else amount_raw
        if expected_raw <= max_withdraw:
            return ("redeem" if full_exit else "withdraw", expected_raw)
        if not emergency:
            raise ValueError(
                f"withdraw {Decimal(expected_raw) / scale} exceeds available liquidity "
                f"(maxWithdraw {Decimal(max_withdraw) / scale})"
            )
        # Bad-debt exit: take whatever cash the vault has; retry the rest later.
        return ("none", 0) if max_withdraw == 0 else ("withdraw", max_withdraw)

    async def _withdraw_morpho_vault(
        self, token: str, amount: Decimal, emergency: bool = False
    ) -> Dict[str, Any]:
        """Withdraw from the allowlisted Morpho vault.

        If `amount` covers (nearly) the whole position, redeem every share so
        no dust is stranded and a stale tracked amount slightly above the real
        balance cannot revert. Otherwise withdraw exactly `amount`. Normally
        refuses before broadcasting if the vault lacks the liquidity
        (maxWithdraw); with `emergency=True` it withdraws min(request,
        maxWithdraw) and returns success=False with no tx when maxWithdraw is
        0. Not gated by the vault guard: exits must always work. Results carry
        `amount_out` and `remaining` (position left in the vault).
        """
        spec, vault = self._morpho_vault(token)
        wallet_address = await self.wallet.get_address()
        scale = Decimal(10**spec.asset_decimals)
        shares = vault.functions.balanceOf(wallet_address).call()
        if shares == 0:
            raise ValueError(f"No {spec.label} shares to withdraw")
        position_raw = vault.functions.previewRedeem(shares).call()
        amount_raw = int(amount * scale)
        if amount_raw <= 0:
            raise ValueError(f"Invalid Morpho vault withdraw amount: {amount}")
        max_withdraw = vault.functions.maxWithdraw(wallet_address).call()
        try:
            mode, out_raw = self._plan_vault_withdraw(
                position_raw, amount_raw, max_withdraw, emergency, scale
            )
        except ValueError as e:
            raise ValueError(f"{spec.label}: {e} {token}") from e
        amounts = {
            "mode": mode,
            "amount_out": Decimal(out_raw) / scale,
            "remaining": Decimal(position_raw - out_raw) / scale if mode != "redeem" else Decimal(0),
        }
        if mode == "none":
            logger.warning(f"{spec.label}: no withdrawable liquidity; nothing sent")
            return {"success": False, "error": "vault has no withdrawable liquidity", **amounts}

        logger.info(f"Withdrawing {amounts['amount_out']} {token} from {spec.label} ({mode})...")
        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would {mode} {amounts['amount_out']} {token} from {spec.label}")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_withdraw_morpho_{token}",
                "gas_used": 350000,
                "dry_run": True,
                **amounts,
            }

        fn = (
            vault.functions.redeem(shares, wallet_address, wallet_address)
            if mode == "redeem"
            else vault.functions.withdraw(out_raw, wallet_address, wallet_address)
        )
        tx_hash, receipt = await self._send_vault_tx(spec.address, fn, wallet_address)
        result = await self._vault_result(
            "withdraw", spec, token, amounts["amount_out"], tx_hash, receipt
        )
        return {**result, **amounts}

    async def _vault_result(
        self,
        action: str,
        spec: VaultSpec,
        token: str,
        amount: Decimal,
        tx_hash: str,
        receipt: Any,
    ) -> Dict[str, Any]:
        """Audit-log a confirmed vault tx and build the standard result dict."""
        success = receipt["status"] == 1
        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO if success else AuditSeverity.ERROR,
            f"Morpho vault {action} {amount} {token} ({spec.label})",
            metadata={
                "protocol": "Morpho",
                "vault": spec.address,
                "token": token,
                "amount": str(amount),
                "tx_hash": tx_hash,
                "success": success,
            },
        )
        if success:
            logger.info(f"✅ Morpho vault {action} {amount} {token}: {tx_hash}")
        else:
            logger.error(f"❌ Morpho vault {action} reverted: {tx_hash}")
        return {
            "success": success,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "block_number": receipt["blockNumber"],
            "protocol": "Morpho",
            "action": action,
        }

    # ================================================================
    # UNISWAP V3 SWAP METHODS
    # ================================================================

    async def execute_swap(
        self,
        token_in: str,
        token_out: str,
        amount_in: Decimal,
        slippage_percent: Decimal = Decimal("0.5"),
        fee_tier: int = 3000,
    ) -> Dict[str, Any]:
        """Execute token swap via Uniswap V3.

        Args:
            token_in: Input token symbol (e.g., "USDC")
            token_out: Output token symbol (e.g., "WETH")
            amount_in: Amount of input token
            slippage_percent: Maximum slippage tolerance (default 0.5%)
            fee_tier: Uniswap pool fee tier (500, 3000, or 10000)

        Returns:
            Transaction receipt with swap details
        """
        from src.protocols.uniswap_v3_router import UniswapV3Router
        from src.protocols.uniswap_v3_quoter import UniswapV3Quoter

        logger.info(f"Swapping {amount_in} {token_in} → {token_out}...")

        wallet_address = await self.wallet.get_address()

        # Get token addresses and decimals
        token_in_address = self._get_token_address(token_in)
        token_out_address = self._get_token_address(token_out)

        token_in_contract = self.w3.eth.contract(address=token_in_address, abi=ERC20_ABI)
        token_out_contract = self.w3.eth.contract(address=token_out_address, abi=ERC20_ABI)

        token_in_decimals = token_in_contract.functions.decimals().call()
        token_out_decimals = token_out_contract.functions.decimals().call()

        amount_in_wei = int(amount_in * Decimal(10**token_in_decimals))

        # Get quote for expected output
        quoter = UniswapV3Quoter(self.w3, self.network)
        quote_result = await quoter.quote_exact_input(
            token_in=token_in,
            token_out=token_out,
            amount_in=amount_in,
            fee_tier=fee_tier,
        )

        if not quote_result:
            return {
                "success": False,
                "error": f"Could not get quote for {token_in} → {token_out}",
            }

        expected_out = quote_result.amount_out  # raw units
        expected_out_formatted = quote_result.amount_out_formatted

        # Calculate minimum output with slippage
        slippage_multiplier = (Decimal("100") - slippage_percent) / Decimal("100")
        amount_out_min = int(Decimal(str(expected_out)) * slippage_multiplier)
        amount_out_min_formatted = Decimal(str(amount_out_min)) / Decimal(10**token_out_decimals)

        logger.info(
            f"Quote: {amount_in} {token_in} → {expected_out_formatted} {token_out} "
            f"(min: {amount_out_min_formatted})"
        )

        # Check and approve swap router
        from src.utils.constants import UNISWAP_V3_ADDRESSES
        router_address = UNISWAP_V3_ADDRESSES[self.network]["swap_router_02"]

        # Extended ERC20 ABI with allowance
        extended_erc20_abi = ERC20_ABI + [{
            "inputs": [
                {"internalType": "address", "name": "owner", "type": "address"},
                {"internalType": "address", "name": "spender", "type": "address"},
            ],
            "name": "allowance",
            "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        }]

        token_with_allowance = self.w3.eth.contract(
            address=token_in_address,
            abi=extended_erc20_abi
        )

        current_allowance = token_with_allowance.functions.allowance(
            wallet_address, router_address
        ).call()

        if current_allowance < amount_in_wei:
            logger.info(f"Approving Uniswap V3 Router to spend {token_in}...")

            max_uint256 = 2**256 - 1
            approve_tx_data = token_in_contract.functions.approve(
                router_address, max_uint256
            ).build_transaction({
                "from": wallet_address,
                "nonce": self.w3.eth.get_transaction_count(wallet_address),
            })

            if not self.dry_run_mode:
                approve_tx_hash = await self.wallet.send_transaction(
                    to=token_in_address,
                    data=approve_tx_data["data"],
                    value=Decimal("0"),
                )
                approve_receipt = self.w3.eth.wait_for_transaction_receipt(approve_tx_hash)

                if approve_receipt["status"] != 1:
                    return {
                        "success": False,
                        "error": "Approval transaction failed",
                        "tx_hash": approve_tx_hash,
                    }
                logger.info(f"✅ Approval complete: {approve_tx_hash}")

        if self.dry_run_mode:
            logger.info(f"[DRY RUN] Would swap {amount_in} {token_in} → {expected_out_formatted} {token_out}")
            return {
                "success": True,
                "tx_hash": f"0xdryrun_swap_{token_in}_{token_out}",
                "gas_used": 150000,
                "dry_run": True,
                "amount_in": str(amount_in),
                "expected_out": str(expected_out_formatted),
                "token_in": token_in,
                "token_out": token_out,
            }

        # Build and execute swap
        router = UniswapV3Router(self.w3, self.network)
        swap_tx = router.build_exact_input_single_swap(
            token_in=token_in_address,
            token_out=token_out_address,
            amount_in=amount_in_wei,
            amount_out_minimum=amount_out_min,
            recipient=wallet_address,
            fee_tier=fee_tier,
        )

        # Update nonce
        swap_tx["nonce"] = self.w3.eth.get_transaction_count(wallet_address)

        # Execute swap
        tx_hash = await self.wallet.send_transaction(
            to=router_address,
            data=swap_tx["data"],
            value=Decimal("0"),
        )

        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash)

        # Get actual output amount from logs (simplified - just report success)
        result = {
            "success": receipt["status"] == 1,
            "tx_hash": tx_hash,
            "gas_used": receipt["gasUsed"],
            "block_number": receipt["blockNumber"],
            "amount_in": str(amount_in),
            "token_in": token_in,
            "token_out": token_out,
            "expected_out": str(expected_out_formatted),
        }

        await self.audit_logger.log_event(
            AuditEventType.TRANSACTION_SUBMITTED,
            AuditSeverity.INFO,
            f"Swapped {amount_in} {token_in} → {token_out}",
            metadata={
                "token_in": token_in,
                "token_out": token_out,
                "amount_in": str(amount_in),
                "expected_out": str(expected_out_formatted),
                "tx_hash": tx_hash,
            },
        )

        logger.info(f"✅ Swap successful: {tx_hash}")
        return result

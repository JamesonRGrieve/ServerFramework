# SPDX-License-Identifier: AGPL-3.0-or-later
"""Crypto wallets: exact amounts, Bitcoin coin selection, key generation
that round-trips, transactions signed here (checked by parsing them
back), address checks per chain and network, watch-only wallets that
cannot send, reads on Bitcoin, Ethereum and Solana through stand-in
nodes (on mainnet, Sepolia and devnet with ZEPHYREX_TEST_LIVE=1), and
live sends from funded test wallets."""

import json
import socket
from decimal import Decimal
from typing import Any

import httpx
import pytest

from zephyrex.extensions.crypto.EXT_Crypto import EXT_Crypto, from_units, to_units
from zephyrex.extensions.crypto.PRV_Bitcoin import (
    DUST_SATS,
    PRV_Bitcoin_Crypto,
    select_coins,
    vsize,
)
from zephyrex.extensions.crypto.PRV_Ethereum import PRV_Ethereum_Crypto
from zephyrex.extensions.crypto.PRV_Solana import PRV_Solana_Crypto
from zephyrex.testing.mail_api_servers import (
    LOOPBACK,
    Answer,
    LoopbackAPIServer,
    RecordedRequest,
)
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    InvalidInputExternalError,
    TransientExternalError,
)
from zephyrex.testing.network import (  # noqa: F401 - stand_in is a fixture
    live,
    stand_in,
)

GENESIS = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
SEPOLIA_RPC = "https://ethereum-sepolia-rpc.publicnode.com"
SOLANA_DEVNET = "https://api.devnet.solana.com"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
# A node's name for the rebinding tests, and the public address it first
# answers with: only ever checked, never connected to (the guard refuses
# the documentation ranges, so it is an ordinary public address).
REBINDING = "node.example.test"
PUBLIC = "93.184.215.14"


def answering(url: str) -> pytest.MarkDecorator:
    """A public node that stops answering mid-test (the provider raises
    TransientExternalError) is not a defect here. Any other failure, a wrong
    answer from a live node included, still fails."""
    return pytest.mark.xfail(
        raises=TransientExternalError, reason=f"{url} stopped answering"
    )


def utxo(value: int, confirmed: bool = True, n: int = 0) -> dict:
    return {
        "txid": f"{n:064x}",
        "vout": 0,
        "value": value,
        "status": {"confirmed": confirmed},
    }


class TestAmounts:
    @pytest.mark.parametrize(
        "amount, decimals, units",
        [
            ("0.0005", 8, 50_000),
            ("1", 18, 10**18),
            (Decimal("0.1"), 9, 100_000_000),
            ("0.000000001", 9, 1),
            (3, 8, 300_000_000),
        ],
    )
    def test_exact(self, amount, decimals, units):
        assert to_units(amount, decimals) == units

    @pytest.mark.parametrize("amount", ["0.000000001", "0", "-1", "abc", "nan", "inf"])
    def test_refused(self, amount):
        with pytest.raises(InvalidInputExternalError):
            to_units(amount, 8)

    def test_display(self):
        assert from_units(50_000, 8) == "0.0005"
        assert from_units(10**18, 18) == "1"
        assert from_units(0, 9) == "0"


class TestCoinSelection:
    def test_largest_first_with_change(self):
        inputs, fee, change = select_coins(
            [utxo(10_000, n=1), utxo(90_000, n=2), utxo(50_000, False, n=3)],
            50_000,
            2.0,
        )
        assert [u["value"] for u in inputs] == [90_000]
        assert fee == 2 * vsize(1, 2)
        assert change == 90_000 - 50_000 - fee

    def test_dust_change_goes_to_the_fee(self):
        fee_rate = 1.0
        amount = 100_000 - vsize(1, 2) - DUST_SATS + 1
        inputs, fee, change = select_coins([utxo(100_000)], amount, fee_rate)
        assert change == 0 and fee == 100_000 - amount

    def test_unconfirmed_funds_do_not_count(self):
        with pytest.raises(InvalidInputExternalError, match="insufficient"):
            select_coins([utxo(1_000_000, confirmed=False)], 1_000, 1.0)


class TestKeys:
    def test_bitcoin(self, provider_instance):
        created = EXT_Crypto._chain("bitcoin").generate("testnet")
        assert created["address"].startswith("tb1q")
        instance = provider_instance(
            PRV_Bitcoin_Crypto,
            api_key=created["private_key"],
            settings={"network": "testnet"},
        )
        assert PRV_Bitcoin_Crypto.address(instance) == created["address"]

    def test_ethereum(self, provider_instance):
        created = PRV_Ethereum_Crypto.generate(None)
        assert len(created["mnemonic"].split()) == 12
        instance = provider_instance(
            PRV_Ethereum_Crypto, api_key=created["private_key"]
        )
        assert PRV_Ethereum_Crypto.address(instance) == created["address"]

    def test_solana(self, provider_instance):
        created = PRV_Solana_Crypto.generate(None)
        instance = provider_instance(PRV_Solana_Crypto, api_key=created["private_key"])
        assert PRV_Solana_Crypto.address(instance) == created["address"]


class TestSigning:
    def test_a_bitcoin_payment_signs_and_parses_back(self):
        from bitcoinlib.keys import Key
        from bitcoinlib.transactions import Transaction

        key = Key(network="testnet")
        to = Key(network="testnet").address(encoding="bech32", script_type="p2wpkh")
        raw = PRV_Bitcoin_Crypto.sign(
            key, "testnet", [utxo(100_000, n=7)], to, 60_000, 39_000
        )
        parsed = Transaction.parse_hex(raw, network="testnet")
        assert [(o.address, o.value) for o in parsed.outputs] == [
            (to, 60_000),
            (key.address(encoding="bech32", script_type="p2wpkh"), 39_000),
        ]
        assert parsed.witness_type == "segwit"

    def test_a_solana_transfer_signs(self):
        from solders.hash import Hash
        from solders.keypair import Keypair
        from solders.transaction import Transaction

        payer, to = Keypair(), Keypair().pubkey()
        raw = PRV_Solana_Crypto.signed_transfer(payer, to, 5_000, Hash.default())
        Transaction.from_bytes(raw).verify()


class TestAddresses:
    def test_a_testnet_address_is_refused_on_mainnet(self):
        testnet = PRV_Bitcoin_Crypto.generate("testnet")["address"]
        with pytest.raises(InvalidInputExternalError):
            PRV_Bitcoin_Crypto.checked_address(testnet, "bitcoin")
        assert PRV_Bitcoin_Crypto.checked_address(GENESIS, "bitcoin") == GENESIS

    @pytest.mark.parametrize(
        "check, address",
        [
            (PRV_Ethereum_Crypto.checked_address, "0x123"),
            (PRV_Ethereum_Crypto.checked_address, GENESIS),
            (PRV_Solana_Crypto.checked_address, "0xabc"),
        ],
    )
    def test_malformed(self, check, address):
        with pytest.raises(InvalidInputExternalError):
            check(address)

    async def test_a_watch_only_wallet_cannot_send(self, provider_instance):
        instance = provider_instance(PRV_Bitcoin_Crypto, settings={"address": GENESIS})
        with pytest.raises(InvalidInputExternalError, match="watch-only"):
            await PRV_Bitcoin_Crypto.send_amount(instance, GENESIS, "0.0001")

    def test_an_rpc_url_on_the_private_network_is_refused(self, provider_instance):
        instance = provider_instance(
            PRV_Ethereum_Crypto, settings={"rpc_url": "http://169.254.169.254/"}
        )
        with pytest.raises(InvalidInputExternalError):
            PRV_Ethereum_Crypto.endpoint(instance, "rpc_url")

    def test_ccip_read_is_off(self, provider_instance, unsent_to_sepolia):
        instance = provider_instance(
            PRV_Ethereum_Crypto, settings={"rpc_url": SEPOLIA_RPC}
        )
        web3 = PRV_Ethereum_Crypto._web3(instance)
        assert web3.provider.global_ccip_read_enabled is False

    async def test_a_contracts_offchain_lookup_is_never_fetched(
        self, provider_instance, monkeypatch, unsent_to_sepolia
    ):
        """A token contract is the caller's to name; one answering with an
        EIP-3668 OffchainLookup must not make the server fetch its URLs
        (CVE-2026-40072: SSRF past the guard)."""
        from web3.eth import async_eth
        from web3.exceptions import OffchainLookup

        fetched = []

        async def handler(payload, *args, **kwargs):
            fetched.append(payload["urls"])
            raise AssertionError("the server followed a contract's lookup")

        async def reverted(*args, **kwargs):
            raise OffchainLookup({"urls": ["http://169.254.169.254/{data}"]})

        monkeypatch.setattr(async_eth, "async_handle_offchain_lookup", handler)
        instance = provider_instance(
            PRV_Ethereum_Crypto, settings={"rpc_url": SEPOLIA_RPC}
        )
        web3 = PRV_Ethereum_Crypto._web3(instance)
        # The node's answer: the contract reverted with OffchainLookup. (On the
        # instance: web3's Method descriptor refuses reads off the class.)
        monkeypatch.setattr(web3.eth, "_call", reverted)
        with pytest.raises(OffchainLookup):
            await web3.eth.call({"to": ZERO_ADDRESS, "data": "0x70a08231"})
        assert fetched == []


GENESIS_TX = "4a5e1e4baab89f3a32518a88c31bc87f618f76673e2cc77ab2127b7afdeda33b"
# A real blockhash (base58, 32 bytes): solana-py parses it.
BLOCKHASH = "EkSnNWid2cvwEVnVx9aBqawnmiCNiDgp3gUdkDPTKN1N"

# Mainnet's answer for a version 1 transaction (slot 467968688), with its
# account, instruction, balance and log lists shortened.
V1_TRANSACTION: dict = {
    "blockTime": 1794366913,
    "meta": {
        "computeUnitsConsumed": 170126,
        "costUnits": 178142,
        "err": None,
        "fee": 5000,
        "innerInstructions": [],
        "loadedAddresses": {"readonly": [], "writable": []},
        "logMessages": [],
        "postBalances": [2632261706, 2207280],
        "postTokenBalances": [],
        "preBalances": [2632269352, 2207280],
        "preTokenBalances": [],
        "rewards": [],
        "status": {"Ok": None},
    },
    "slot": 467968688,
    "transaction": {
        "message": {
            "accountKeys": [
                "DcQNaByvstRZCERvb9UJHgHiQe8YX2FMdPptM86psQyz",
                "7eoSSCvNpRi9r1tuta95n3ycUthyCZ5dYRjFqosmWT13",
            ],
            "header": {
                "numReadonlySignedAccounts": 0,
                "numReadonlyUnsignedAccounts": 1,
                "numRequiredSignatures": 1,
            },
            "instructions": [],
            "recentBlockhash": "FtxNcN24VaKQ4iUVC1DrQForAHS9kWx3WMgqen2ScKfG",
            "transactionConfig": {
                "computeUnitLimit": 196064,
                "heapSize": None,
                "loadedAccountsDataSizeLimit": 8455169,
                "priorityFee": None,
            },
        },
        "signatures": [
            "4khSZP72pqf5vQr2aB5NnfZkjNCeHQ4U5eDvyw8CwmT6ZYKEjwZ5esLoXs5RWy1mRvfpsPXEwWKQ7wJNMjQVZYgr",
        ],
    },
    "transactionIndex": 14,
    "version": 1,
}


def esplora(request: httpx.Request) -> httpx.Response:
    """Blockstream's Esplora API for the genesis address."""
    answers = {
        f"/api/address/{GENESIS}": {
            "address": GENESIS,
            "chain_stats": {"funded_txo_sum": 5_731_000_000, "spent_txo_sum": 0},
            "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0},
        },
        "/api/fee-estimates": {"1": 21.3, "6": 9.2, "144": 1.0},
        f"/api/address/{GENESIS}/txs": [
            {
                "txid": GENESIS_TX,
                "status": {
                    "confirmed": True,
                    "block_height": 0,
                    "block_time": 1231006505,
                },
                "fee": 0,
                "vin": [],
                "vout": [{"scriptpubkey_address": GENESIS, "value": 5_000_000_000}],
            }
        ],
    }
    found = answers.get(request.url.path)
    if found is None:
        return httpx.Response(404, text="Not Found")
    return httpx.Response(200, json=found)


def json_rpc(results: dict, calls: list):
    """A JSON-RPC node answering each method in ``results``; ``calls``
    records (method, params)."""

    def answer(payload: bytes) -> bytes:
        request = json.loads(payload)
        calls.append((request["method"], request.get("params")))
        if request["method"] in results:
            reply = {"result": results[request["method"]]}
        else:
            reply = {"error": {"code": -32601, "message": "the method does not exist"}}
        return json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}).encode()

    return answer


@pytest.fixture
def unsent_to_sepolia(stand_in) -> None:
    """The Sepolia node stood in for a test that sends it nothing: the
    guard's check of the node's URL then resolves no real name."""

    def unexpected(request):
        raise AssertionError(f"sent {request.method} {request.url}")

    stand_in.on(httpx.URL(SEPOLIA_RPC).host, unexpected)


@pytest.fixture
def sepolia(stand_in) -> list:
    """A stand-in Sepolia node: web3's posts go through the provider's
    ProviderHTTPClient, so the stand-in answers them like any other."""
    calls: list = []
    node = json_rpc(
        {
            "eth_getBalance": hex(2 * 10**18),
            "eth_getBlockByNumber": {
                "number": "0x10",
                "hash": "0x" + "11" * 32,
                "baseFeePerGas": hex(7 * 10**9),
            },
            "eth_maxPriorityFeePerGas": hex(10**9),
        },
        calls,
    )

    stand_in.on(
        "ethereum-sepolia-rpc.publicnode.com",
        lambda request: httpx.Response(
            200,
            content=node(request.content),
            headers={"Content-Type": "application/json"},
        ),
    )
    return calls


class TestChainReads:
    """Each chain's answers read through a stand-in node or API."""

    async def test_bitcoin(
        self, provider_instance, rotation_over, monkeypatch, stand_in
    ):
        stand_in.on("blockstream.info", esplora)
        wallet = provider_instance(PRV_Bitcoin_Crypto, settings={"address": GENESIS})
        monkeypatch.setattr(EXT_Crypto, "_root_rotation_cache", rotation_over(wallet))
        balance = await EXT_Crypto.get_balance(wallet.name)
        assert balance["address"] == GENESIS and balance["units"] == 5_731_000_000
        assert balance["pending_units"] == 0
        fees = await EXT_Crypto.estimate_fee(wallet.name)
        assert fees["sats_per_vbyte"] == 9.2 and fees["target_blocks"] == 6
        history = await EXT_Crypto.list_transactions(wallet.name, limit=2)
        assert [tx["tx_id"] for tx in history] == [GENESIS_TX]
        assert history[0]["outputs"] == [{"address": GENESIS, "units": 5_000_000_000}]

    async def test_ethereum(self, provider_instance, sepolia):
        wallet = provider_instance(
            PRV_Ethereum_Crypto,
            settings={"address": ZERO_ADDRESS, "rpc_url": SEPOLIA_RPC},
        )
        balance = await PRV_Ethereum_Crypto.balance(wallet, None)
        assert balance["units"] == 2 * 10**18 and balance["amount"] == "2"
        fees = await PRV_Ethereum_Crypto.fee_estimate(wallet)
        # Twice the base fee for headroom, plus the tip: 2 * 7 + 1 gwei.
        assert Decimal(fees["max_fee_gwei"]) == 15
        assert sepolia[0] == ("eth_getBalance", [ZERO_ADDRESS, "latest"])

    async def test_solana(self, provider_instance, stand_in):
        calls: list = []
        node = json_rpc(
            {
                "getBalance": {"context": {"slot": 1}, "value": 0},
                "getLatestBlockhash": {
                    "context": {"slot": 1},
                    "value": {"blockhash": BLOCKHASH, "lastValidBlockHeight": 100},
                },
                "getFeeForMessage": {"context": {"slot": 1}, "value": 5000},
            },
            calls,
        )
        stand_in.on(
            "api.devnet.solana.com",
            lambda request: httpx.Response(
                200,
                content=node(request.content),
                headers={"Content-Type": "application/json"},
            ),
        )
        fresh = PRV_Solana_Crypto.generate(None)["address"]
        wallet = provider_instance(
            PRV_Solana_Crypto, settings={"address": fresh, "rpc_url": SOLANA_DEVNET}
        )
        assert (await PRV_Solana_Crypto.balance(wallet, None))["units"] == 0
        assert (await PRV_Solana_Crypto.fee_estimate(wallet))["transfer_fee_units"] == (
            5000
        )
        assert calls[0][0] == "getBalance" and calls[0][1][0] == fresh

    async def test_a_version_1_transaction_is_found(self, provider_instance, stand_in):
        """A version 1 transaction is read, not refused as bad input: the
        node refuses a lookup that accepts only up to version 0 (as mainnet
        did for this one, 2026-11-11, issue 284). The answer is mainnet's,
        with its lists shortened."""
        signature = V1_TRANSACTION["transaction"]["signatures"][0]
        calls: list = []

        def node(request: httpx.Request) -> httpx.Response:
            call = json.loads(request.content)
            calls.append((call["method"], call["params"]))
            if call["params"][1].get("maxSupportedTransactionVersion", 0) < 1:
                reply: dict = {
                    "error": {
                        "code": -32015,
                        "message": "Transaction version (1) is not supported by "
                        "the requesting client",
                    }
                }
            else:
                reply = {"result": V1_TRANSACTION}
            body = json.dumps({"jsonrpc": "2.0", "id": call["id"], **reply})
            return httpx.Response(
                200, content=body.encode(), headers={"Content-Type": "application/json"}
            )

        stand_in.on("api.devnet.solana.com", node)
        wallet = provider_instance(
            PRV_Solana_Crypto,
            settings={
                "address": PRV_Solana_Crypto.generate(None)["address"],
                "rpc_url": SOLANA_DEVNET,
            },
        )
        found = await PRV_Solana_Crypto.transaction(wallet, signature)
        assert found["slot"] == 467968688 and found["block_time"] == 1794366913
        assert found["succeeded"] is True and found["fee_units"] == 5000
        assert [method for method, _ in calls] == ["getTransaction"]


class Recorder(LoopbackAPIServer):
    """Records every request, answering each with ``status`` (a redirect
    to ``location`` when set) or a JSON-RPC result."""

    def __init__(self, status: int = 200, location: str = "") -> None:
        super().__init__()
        self.status, self.location = status, location

    def answer(self, request: RecordedRequest) -> Answer:
        return self.status, {"jsonrpc": "2.0", "id": 0, "result": "0x0"}

    def _handler(self) -> Any:
        handler = super()._handler()
        server = self

        def send_header(request: Any, keyword: str, value: str) -> None:
            handler.send_header(request, keyword, value)
            if keyword == "Content-Type" and server.location:
                handler.send_header(request, "Location", server.location)

        return type("Redirecting", (handler,), {"send_header": send_header})


@pytest.fixture
def rebinding(monkeypatch) -> None:
    """:data:`REBINDING` answers its first lookup with a public address and
    every later one with the server's own loopback: the DNS rebinding a
    check that resolves once, apart from the connection, lets through."""
    real = socket.getaddrinfo
    asked: list = []

    def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == REBINDING:
            asked.append(host)
            if len(asked) == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port))]
            host = LOOPBACK
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


class TestTheNodeIsReachedOnlyAsChecked:
    """A node's address is checked where it is connected to, not only when
    it is configured, and no redirect is followed past the check."""

    @pytest.fixture(autouse=True)
    def guarded(self, monkeypatch) -> None:
        monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
        monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)

    async def test_an_ethereum_node_rebinding_to_the_servers_network_is_refused(
        self, provider_instance, rebinding
    ):
        with Recorder() as node:
            wallet = provider_instance(
                PRV_Ethereum_Crypto,
                settings={
                    "address": ZERO_ADDRESS,
                    "rpc_url": f"http://{REBINDING}:{node.port}",
                },
            )
            with pytest.raises(InvalidInputExternalError):
                await PRV_Ethereum_Crypto.balance(wallet, None)
        assert node.requests == []

    async def test_a_solana_node_rebinding_to_the_servers_network_is_refused(
        self, provider_instance, rebinding
    ):
        with Recorder() as node:
            wallet = provider_instance(
                PRV_Solana_Crypto,
                settings={
                    "address": PRV_Solana_Crypto.generate(None)["address"],
                    "rpc_url": f"http://{REBINDING}:{node.port}",
                },
            )
            with pytest.raises(InvalidInputExternalError):
                await PRV_Solana_Crypto.balance(wallet, None)
        assert node.requests == []

    async def test_an_ethereum_node_cannot_redirect_past_the_guard(
        self, provider_instance, monkeypatch
    ):
        with (
            Recorder() as inside,
            Recorder(status=307, location=f"{inside.base_url}/") as node,
        ):
            monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", node.host)
            wallet = provider_instance(
                PRV_Ethereum_Crypto,
                settings={"address": ZERO_ADDRESS, "rpc_url": node.base_url},
            )
            with pytest.raises(BaseExternalError):
                await PRV_Ethereum_Crypto.balance(wallet, None)
        assert len(node.requests) == 1 and inside.requests == []


class TestChainReadsLive:
    """The same reads on the real chains (ZEPHYREX_TEST_LIVE=1)."""

    @live("https://blockstream.info")
    async def test_bitcoin_mainnet(self, provider_instance, rotation_over, monkeypatch):
        wallet = provider_instance(PRV_Bitcoin_Crypto, settings={"address": GENESIS})
        monkeypatch.setattr(EXT_Crypto, "_root_rotation_cache", rotation_over(wallet))
        balance = await EXT_Crypto.get_balance(wallet.name)
        assert balance["address"] == GENESIS and balance["units"] >= 50 * 10**8
        fees = await EXT_Crypto.estimate_fee(wallet.name)
        assert fees["sats_per_vbyte"] > 0
        history = await EXT_Crypto.list_transactions(wallet.name, limit=2)
        assert history and history[0]["tx_id"]

    @live(SEPOLIA_RPC)
    @answering(SEPOLIA_RPC)
    async def test_sepolia(self, provider_instance):
        wallet = provider_instance(
            PRV_Ethereum_Crypto,
            settings={"address": ZERO_ADDRESS, "rpc_url": SEPOLIA_RPC},
        )
        balance = await PRV_Ethereum_Crypto.balance(wallet, None)
        assert balance["units"] >= 0
        fees = await PRV_Ethereum_Crypto.fee_estimate(wallet)
        assert Decimal(fees["max_fee_gwei"]) > 0

    @live(SOLANA_DEVNET)
    @answering(SOLANA_DEVNET)
    async def test_solana_devnet(self, provider_instance):
        fresh = PRV_Solana_Crypto.generate(None)["address"]
        wallet = provider_instance(
            PRV_Solana_Crypto, settings={"address": fresh, "rpc_url": SOLANA_DEVNET}
        )
        assert (await PRV_Solana_Crypto.balance(wallet, None))["units"] == 0
        assert (await PRV_Solana_Crypto.fee_estimate(wallet))["transfer_fee_units"] > 0


class TestLiveSends:
    """A funded test wallet pays itself the smallest amount."""

    @pytest.mark.external_api(provider="bitcoin_testnet_wallet")
    async def test_bitcoin(self, provider_instance, sandbox_credentials_for):
        creds = sandbox_credentials_for("bitcoin_testnet_wallet")
        wallet = provider_instance(
            PRV_Bitcoin_Crypto,
            api_key=creds["BITCOIN_TESTNET_WIF"],
            settings={"network": "testnet"},
        )
        sent = await PRV_Bitcoin_Crypto.send_amount(
            wallet, PRV_Bitcoin_Crypto.address(wallet), "0.00001"
        )
        assert len(sent["tx_id"]) == 64

    @pytest.mark.external_api(provider="sepolia_wallet")
    async def test_sepolia(self, provider_instance, sandbox_credentials_for):
        creds = sandbox_credentials_for("sepolia_wallet")
        wallet = provider_instance(
            PRV_Ethereum_Crypto,
            api_key=creds["SEPOLIA_PRIVATE_KEY"],
            settings={"rpc_url": creds["SEPOLIA_RPC_URL"]},
        )
        sent = await PRV_Ethereum_Crypto.send_amount(
            wallet, PRV_Ethereum_Crypto.address(wallet), "0.000001"
        )
        assert sent["tx_id"].startswith("0x")

    @pytest.mark.external_api(provider="solana_devnet_wallet")
    async def test_solana(self, provider_instance, sandbox_credentials_for):
        creds = sandbox_credentials_for("solana_devnet_wallet")
        wallet = provider_instance(
            PRV_Solana_Crypto,
            api_key=creds["SOLANA_DEVNET_SECRET"],
            settings={"rpc_url": SOLANA_DEVNET},
        )
        sent = await PRV_Solana_Crypto.send_amount(
            wallet, PRV_Solana_Crypto.address(wallet), "0.000001"
        )
        assert sent["tx_id"]

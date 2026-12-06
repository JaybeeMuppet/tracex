"""A synthetic theft case for engine tests, shaped like a real investigation.

    victim V1 --500 ETH--> T1 (theft wallet 1)
    victim V2 --300k USDT, 50 ETH--> T2 (theft wallet 2)

    T1 --200 ETH--> H1 --239 ETH--> DEP1 --238.9 ETH--> Coinbase 1 (exchange)
    T1 --150 ETH--> H2 --100 ETH--> Tornado Cash 100 ETH pool (mixer)
                       --49 ETH--> H3 (funds sit: dormant)
    T1 --100 ETH--> Binance 14 (exchange)
    T1 --0.01 ETH--> DUST (below threshold: not followed)
    T2 --40 ETH--> H1 (flows from both theft wallets meet here)
    T2 --299k USDT--> H4 --298k USDT--> Binance 8 (exchange)

    H2 sent 5 ETH to PRE *before* the stolen funds arrived: must be ignored.
    H2 --1 ETH--> SVC, an unlabelled but very busy address: must not be expanded.
    A spam token "visit-claim.com" lands in T1: must be ignored.
    T2 --9 ETH--> CF_DEP --9 ETH--> Chainflip Vault (cross-chain bridge)
    Later, H4 receives 5M USDT from OTHER (unrelated money) and sends 5M to
    Binance 8. H4 only ever held 299k of traced USDT, so the trace may only
    attribute what is left of that (1k) to the later transfer.

All addresses are made up except the public labelled services.
"""

from tests.fake_explorer import FakeExplorer, token_item, tx_item


def a(byte: str) -> str:
    return "0x" + byte * 20


V1, V2 = a("11"), a("12")
T1, T2 = a("a1"), a("a2")
H1, H2, H3, H4 = a("c1"), a("c2"), a("c3"), a("c4")
DEP1, DUST, PRE, SVC = a("d1"), a("dd"), a("e1"), a("5c")
OTHER = a("0e")
CF_DEP = a("cf")
CHAINFLIP = "0xf5e10380213880111522dd0efd3dbb45b9f62bcc"
BINANCE14 = "0x28c6c06298d514db089934071355e5743bf21d60"
BINANCE8 = "0xf977814e90da44bfa03b6295a0616a897441acec"
COINBASE1 = "0x71660c4005ba85c37ccec55d0c4493e66fe775d3"
TORNADO100 = "0xa160cdab225685da1d56aa342ad8841c3b53f291"
USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
SPAM = a("5f")

ETH = 10 ** 18
_n = 0


def _hash() -> str:
    global _n
    _n += 1
    return f"0x{_n:064x}"


def build() -> FakeExplorer:
    global _n
    _n = 0
    fake = FakeExplorer(latest_block=10_000)

    def eth(block, frm, to, amount_eth):
        item = tx_item(block, _hash(), frm, to, str(int(amount_eth * ETH)))
        fake.add("txlist", frm, [item])
        fake.add("txlist", to, [item])

    def usdt(block, frm, to, amount):
        item = token_item(block, _hash(), frm, to, str(int(amount * 10 ** 6)), token=USDT)
        fake.add("tokentx", frm, [item])
        fake.add("tokentx", to, [item])

    eth(90, H2, PRE, 5)                 # before the theft: must not be followed
    eth(100, V1, T1, 500)
    usdt(101, V2, T2, 300_000)
    eth(102, V2, T2, 50)
    eth(110, T1, H1, 200)
    eth(111, T1, H2, 150)
    eth(112, T1, BINANCE14, 100)
    eth(113, T1, DUST, 0.01)
    spam = token_item(114, _hash(), SPAM, T1, str(10 ** 21), token=SPAM)
    spam.update(tokenSymbol="visit-claim.com", tokenName="Claim reward at visit-claim.com", tokenDecimal="18")
    fake.add("tokentx", T1, [spam])
    eth(120, T2, H1, 40)
    usdt(121, T2, H4, 299_000)
    eth(130, H1, DEP1, 239)
    eth(131, DEP1, COINBASE1, 238.9)
    eth(140, H2, TORNADO100, 100)
    eth(141, H2, H3, 49)
    usdt(150, H4, BINANCE8, 298_000)
    eth(142, H2, SVC, 1)                # a busy unlabelled service (bridge-like)
    for i in range(30):                 # ... with lots of other users' traffic
        eth(160 + i, SVC, a(f"{0x60 + i:02x}"), 2)
    eth(122, T2, CF_DEP, 9)             # a one-time Chainflip deposit address ...
    eth(123, CF_DEP, CHAINFLIP, 9)      # ... sweeps into the Chainflip Vault (bridge)
    usdt(200, OTHER, H4, 5_000_000)     # unrelated money arrives later
    usdt(201, H4, BINANCE8, 5_000_000)  # ... and leaves: mostly not ours
    return fake

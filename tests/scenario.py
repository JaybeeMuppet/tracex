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
    Funds that come back (loop):
    T1 --30 ETH--> L1 --30 ETH--> L2 (a Safe owned by L1) --30 ETH back--> L1 --30 ETH--> Binance 14
    T2 sent L2 0.02 ETH of gas before the theft (too small to follow, but a link).

    A swap is not an exit:
    T1 --20 ETH--> S1, S1 swaps 20 ETH for 60,000 USDT on Uniswap (one transaction),
    S1 --60,000 USDT--> Kraken. The trace must carry on through the swap.

    H4's first ETH (gas) came from Binance 14: an exchange withdrawal.

    Per-asset tracing, from a third theft wallet T3 (used only in dedicated tests):
    T3 --10 ETH--> M, which already held 20,000 USDT of its own. M sends that USDT
        to Bybit 1, then the 10 ETH to Bybit 2. Only the ETH is stolen.
    T3 --10 ETH--> P. P swaps them for 17,500 USDT (ETH had halved), already holds
        17,500 USDT of its own, and sends 35,000 USDT to Bybit 3. Only 17,500 is stolen.
    T3 --10 ETH--> Q, which held 5 ETH of its own. Q swaps 15 ETH for 30,000 USDT and
        sends it to Bybit 4. 10 of the 15 ETH were stolen, so 20,000 USDT is.
    T3 --5 ETH--> W, which wraps it (ETH to the WETH contract) and sends 5 WETH to Coinbase.
    T3 --500 LINK--> Z1 --500 LINK--> Binance 8 (followed only once LINK is priced).
    T3 --1,000 MOON--> Z2 (a token with no confident price: listed, never followed).
    T3 --0.5 WBTC--> M --> Bybit 2: M gets two assets from T3, which counts as one counterparty.
    Address-poisoning fakes "from" T3: a Cyrillic "ЕТН" and a "UNI" on the wrong contract.
    They are spam: never listed, never priced.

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
L1, L2, S1 = a("b1"), a("b2"), a("b5")
SAFE_COSIGNER = a("99")
UNISWAP_ROUTER = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"
UNISWAP_POOL = a("90")
KRAKEN = "0x2910543af39aba0cd09dbb2d50200b3e800a63d2"
T3, M, P, Q, W, Z1, Z2 = a("a3"), a("e2"), a("e3"), a("e4"), a("e5"), a("e6"), a("e7")
BYBIT1 = "0x1db92e2eebc8e0c075a02bea49a2935bcd2dfcf4"
BYBIT2 = "0xa7a93fd0a276fc1c0197a5b5623ed117786eed06"
BYBIT3 = "0xe1ab8c08294f8ee707d4efa458eab8bbeeb09215"
BYBIT4 = "0xee5b5b923ffce93a870b3104b7ca09c3db80047a"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
LINK = "0x514910771af9ca656af840dff83e8264ecf986ca"      # the real Chainlink contract
MOON, FAKE_ETH, FAKE_UNI = a("33"), a("44"), a("55")
WBTC = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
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
    eth(95, T2, L2, 0.02)               # gas for L2, before the theft ($60: below the threshold)
    eth(96, BINANCE14, H4, 0.01)        # H4's first ETH: withdrawn from Binance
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
    # loop: funds go out and come back
    eth(115, T1, L1, 30)
    eth(116, L1, L2, 30)
    eth(117, L2, L1, 30)
    eth(118, L1, BINANCE14, 30)
    fake.safes[L2] = ([L1, SAFE_COSIGNER], 1)
    # swap: ETH -> USDT in one transaction, then the USDT moves on
    eth(119, T1, S1, 20)
    swap_tx = _hash()
    sell = tx_item(124, swap_tx, S1, UNISWAP_ROUTER, str(20 * ETH))
    sell.update(methodId="0x7ff36ab5", functionName="swapExactETHForTokens(uint256,address[],address,uint256)",
                gasUsed="150000", gasPrice="20000000000")            # 0.003 ETH of gas
    buy = token_item(124, swap_tx, UNISWAP_POOL, S1, str(60_000 * 10 ** 6), token=USDT)
    fake.add("txlist", S1, [sell])
    fake.add("tokentx", S1, [buy])
    usdt(126, S1, KRAKEN, 60_000)
    # --- per-asset tracing (T3)
    def token(block, frm, to, amount, address, symbol, decimals=18, tx=None):
        item = token_item(block, tx or _hash(), frm, to, str(int(amount * 10 ** decimals)), token=address)
        item.update(tokenSymbol=symbol, tokenName=symbol, tokenDecimal=str(decimals))
        fake.add("tokentx", frm, [item])
        fake.add("tokentx", to, [item])

    def swap(block, wallet, eth_amount, usdt_amount):
        tx = _hash()
        fake.add("txlist", wallet, [tx_item(block, tx, wallet, UNISWAP_ROUTER, str(int(eth_amount * ETH)))])
        fake.add("tokentx", wallet, [token_item(block, tx, UNISWAP_POOL, wallet, str(int(usdt_amount * 10 ** 6)))])

    usdt(305, OTHER, M, 20_000)          # M's own money, before the stolen ETH
    eth(310, T3, M, 10)
    usdt(311, M, BYBIT1, 20_000)
    eth(312, M, BYBIT2, 10)
    eth(320, T3, P, 10)
    usdt(321, OTHER, P, 17_500)          # P's own USDT
    swap(322, P, 10, 17_500)             # ETH had halved: 10 ETH -> 17,500 USDT
    usdt(323, P, BYBIT3, 35_000)
    eth(330, OTHER, Q, 5)                # Q's own ETH
    eth(331, T3, Q, 10)
    swap(332, Q, 15, 30_000)
    usdt(333, Q, BYBIT4, 30_000)
    eth(340, T3, W, 5)
    eth(341, W, WETH, 5)                 # wrap: WETH's Deposit emits no Transfer event
    token(342, W, COINBASE1, 5, WETH, "WETH")
    approve = tx_item(343, _hash(), W, LINK, "0")                     # a contract call that moves no value
    approve.update(methodId="0x095ea7b3", functionName="approve(address spender, uint256 amount)")
    fake.add("txlist", W, [approve])
    fake.balances[DEP1] = ETH // 10                                     # DEP1 holds 0.1 ETH on-chain
    token(350, T3, Z1, 500, LINK, "LINK")
    token(351, Z1, BINANCE8, 500, LINK, "LINK")
    token(352, T3, Z2, 1_000, MOON, "MOON")
    token(313, T3, M, 0.5, WBTC, "WBTC", decimals=8)
    token(314, M, BYBIT2, 0.5, WBTC, "WBTC", decimals=8)
    token(353, T3, Z2, 1_111, FAKE_ETH, "\u0415\u0422\u041d")   # Cyrillic look-alike of ETH
    token(354, T3, Z2, 17_563, FAKE_UNI, "UNI")                     # UNI symbol, wrong contract

    usdt(200, OTHER, H4, 5_000_000)     # unrelated money arrives later
    usdt(201, H4, BINANCE8, 5_000_000)  # ... and leaves: mostly not ours
    return fake

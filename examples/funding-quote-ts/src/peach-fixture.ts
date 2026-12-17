/**
 * A Peach success envelope, shaped like the adapter's own test fixture and the live
 * response measured on 2026-12-07 (1 EURC -> 1.086243 USDC, min 1.080811).
 *
 * The rate here is 25 EURC -> 27.06 USDC gross, 1.00% custom fee -> 26.7894 expected,
 * 0.50% slippage -> 26.655453 minimum. Fees are non-zero on purpose: a fixture with zero
 * fees cannot show that fee handling works.
 */
const ROUTER = "0xb3401Af65D38cc51cAeC2DaC2D75cbC33525023d";
const PAYER = "0x000000000000000000000000000000000000002a";

export function peachFixture(amountInBaseUnits: bigint, quoteTsMs: number): unknown {
  // 1 EURC -> 1.0824 USDC gross, then the 1% custom fee, then 0.5% slippage.
  const gross = (amountInBaseUnits * 1_082_400n) / 1_000_000n;
  const expect = gross - gross / 100n;
  const minOut = (expect * 9_950n) / 10_000n;
  return {
    code: 200,
    msg: "success",
    data: {
      request_id: "req_mock_01HQ8Z",
      quote_id: "0x" + "ab".repeat(32),
      quote_ts: quoteTsMs,
      amount_in: amountInBaseUnits.toString(),
      amount_out: gross.toString(),
      expect_amount_out: expect.toString(),
      custom_fee_bps: 100,
      custom_fee_amount: (gross - expect).toString(),
      integrator_fee_amount: ((gross - expect) * 80n / 100n).toString(),
      protocol_fee_amount: ((gross - expect) * 20n / 100n).toString(),
      custom_fee_receiver: "0x1111111111111111111111111111111111111111",
      protocol_cut_bps: 2000,
      deviation_ratio: "",
      contracts: { execution_router: ROUTER },
      gas: 180000,
      execution_mode: "DIRECT_ALLOWANCE",
      execution_status: "TRANSACTION_READY",
      plan_hash: "0x" + "cd".repeat(32),
      aggregator_signature: "0x" + "ef".repeat(65),
      aggregator_signer: "0x1111111111111111111111111111111111111111",
      payer: PAYER,
      executor: PAYER,
      recipient: PAYER,
      tx: {
        to: ROUTER,
        data: "0xdeadbeefdeadbeef",
        value: "0",
        entrypoint: "executePlan",
        amount_out_min: minOut.toString(),
      },
    },
  };
}

/** The payer the fixture quotes for, so `--mock` can read a balance for the same wallet. */
export const FIXTURE_PAYER = PAYER;

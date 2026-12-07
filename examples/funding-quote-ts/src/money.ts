/**
 * Exact money arithmetic — no floating point anywhere near an amount.
 *
 * `0.1 * 1e6` in JavaScript is 100000.00000000001, and `25` EURC as a float cannot
 * represent every 6-decimal amount exactly. Every base-unit conversion in this example
 * therefore works on the decimal string itself and returns a bigint.
 */

const DECIMAL_RE = /^(\d+)(?:\.(\d+))?$/;

/** Scale a decimal string to integer base units exactly. Throws rather than rounding. */
export function toBaseUnits(amount: string, decimals: number): bigint {
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 36) {
    throw new Error(`decimals must be an integer in 0..36, got ${decimals}`);
  }
  const text = amount.trim();
  const match = DECIMAL_RE.exec(text);
  if (!match) {
    throw new Error(`amount must be a plain decimal string, got ${JSON.stringify(amount)}`);
  }
  const whole = match[1];
  const fraction = match[2] ?? "";
  if (fraction.length > decimals) {
    // 25.0000001 EURC cannot be paid at 6 decimals. Refuse; do not round someone's money.
    throw new Error(
      `amount ${text} is finer than ${decimals} decimal places; refusing to round it`,
    );
  }
  return BigInt(whole + fraction.padEnd(decimals, "0"));
}

/** Render integer base units as an exact decimal string (no float, no exponent). */
export function fromBaseUnits(units: bigint, decimals: number): string {
  if (units < 0n) {
    throw new Error(`units must not be negative, got ${units}`);
  }
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 36) {
    throw new Error(`decimals must be an integer in 0..36, got ${decimals}`);
  }
  const digits = units.toString().padStart(decimals + 1, "0");
  const whole = digits.slice(0, digits.length - decimals);
  const fraction = digits.slice(digits.length - decimals);
  return decimals === 0 ? whole : `${whole}.${fraction}`;
}

/** A positive base-unit amount from an int, decimal string or bigint. Rejects floats. */
export function positiveBaseUnits(value: unknown, decimals: number, field: string): bigint {
  if (typeof value === "bigint") {
    if (value <= 0n) throw new Error(`${field} must be positive, got ${value}`);
    return value;
  }
  if (typeof value === "number") {
    // A JS number is a float. 0.01 is not 0.01.
    throw new Error(`${field} must be a decimal string, not a JS number (${value})`);
  }
  if (typeof value !== "string" || value.trim() === "") {
    throw new Error(`${field} must be a decimal string, got ${JSON.stringify(value)}`);
  }
  const units = toBaseUnits(value, decimals);
  if (units <= 0n) throw new Error(`${field} must be positive, got ${value}`);
  return units;
}

import { category, channel, money, ruleName } from './format';

describe('money', () => {
  it.each([
    [125000, 'NGN', '₦1,250.00'],
    [4599, 'GBP', '£45.99'],
    [100, 'USD', '$1.00'],
    [250050, 'EUR', '€2,500.50'],
  ])('formats %i %s in that currency', (minor, currency, shown) => {
    expect(money(minor, currency)).toBe(shown);
  });

  it('divides by the currency own factor, not always 100', () => {
    // Yen has no minor unit, so 500 minor units are 500 yen.
    expect(money(500, 'JPY')).toBe('¥500');
  });
});

describe('labels', () => {
  it('names categories, channels and rules in plain words, and falls back to the code', () => {
    expect(category('4829')).toBe('Money transfer');
    expect(category('1234')).toBe('MCC 1234');
    expect(channel('card_present')).toBe('Card in store');
    expect(ruleName('R002')).toBe('Impossible travel');
    expect(ruleName('R999')).toBe('R999');
  });
});

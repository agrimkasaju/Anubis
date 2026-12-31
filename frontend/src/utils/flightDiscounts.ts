import { FlightDiscountItem } from '../types/orion';

export const ALLOWED_DISCOUNT_HOSTS = new Set<string>([
  'www.qatarairways.com',
  'qatarairways.com',
  'www.emirates.com',
  'emirates.com',
  'www.turkishairlines.com',
  'turkishairlines.com',
  'www.aircanada.com',
  'aircanada.com',
  'www.lufthansa.com',
  'lufthansa.com',
  'www.swiss.com',
  'swiss.com',
  'www.austrian.com',
  'austrian.com',
  'www.etihad.com',
  'etihad.com',
  'www.britishairways.com',
  'britishairways.com',
  'simplycodes.com',
  'www.simplycodes.com',
]);

export function isSafeDiscountUrl(url?: string | null): url is string {
  if (!url || typeof url !== 'string') return false;
  try {
    const parsed = new URL(url.trim());
    return (
      parsed.protocol === 'https:' &&
      !parsed.username &&
      !parsed.password &&
      ALLOWED_DISCOUNT_HOSTS.has(parsed.hostname.toLowerCase())
    );
  } catch {
    return false;
  }
}

export function getSafeDiscountLinks(d: FlightDiscountItem): {
  officialUrl: string | null;
  couponUrl: string | null;
} {
  const officialUrl = isSafeDiscountUrl(d.official_url) ? d.official_url : null;
  const rawCoupon = d.coupon_lookup_url ?? d.web_lookup_url;
  const couponUrl = isSafeDiscountUrl(rawCoupon) ? rawCoupon : null;
  return { officialUrl, couponUrl };
}

export function getValidDiscounts(discounts?: FlightDiscountItem[]): FlightDiscountItem[] {
  return (discounts || []).filter((d) => {
    const { officialUrl, couponUrl } = getSafeDiscountLinks(d);
    const hasPromo = Boolean(d.promo_code && d.promo_code.trim());
    return officialUrl !== null || couponUrl !== null || hasPromo;
  });
}

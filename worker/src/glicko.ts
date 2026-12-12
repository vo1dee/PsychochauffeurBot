// Glicko-2 (Mark Glickman, http://www.glicko.net/glicko/glicko2.pdf), one game per rating period,
// the way lichess applies it. Pure functions, no I/O.

export interface Rating {
  rating: number;      // 1500 to start
  rd: number;          // rating deviation, 350 to start; shrinks as games are played
  volatility: number;  // 0.06 to start
}

export const DEFAULT_RATING: Rating = { rating: 1500, rd: 350, volatility: 0.06 };
export const MIN_RD = 45;
export const MAX_RD = 350;
// A rating is shown with "?" (provisional) while its deviation is above this, as on lichess.
export const PROVISIONAL_RD = 110;

const SCALE = 173.7178;
const TAU = 0.5;
const EPSILON = 0.000001;

function g(phi: number): number {
  return 1 / Math.sqrt(1 + (3 * phi * phi) / (Math.PI * Math.PI));
}

// New rating of `player` after one game against `opponent`; score 1 = win, 0.5 = draw, 0 = loss.
export function updateRating(player: Rating, opponent: Rating, score: number): Rating {
  const mu = (player.rating - 1500) / SCALE;
  const phi = player.rd / SCALE;
  const muJ = (opponent.rating - 1500) / SCALE;
  const phiJ = opponent.rd / SCALE;
  const sigma = player.volatility;

  const gJ = g(phiJ);
  const expected = 1 / (1 + Math.exp(-gJ * (mu - muJ)));
  const v = 1 / (gJ * gJ * expected * (1 - expected));
  const delta = v * gJ * (score - expected);

  // New volatility (step 5, Illinois algorithm).
  const a = Math.log(sigma * sigma);
  const f = (x: number) => {
    const ex = Math.exp(x);
    return (ex * (delta * delta - phi * phi - v - ex)) / (2 * (phi * phi + v + ex) ** 2) - (x - a) / (TAU * TAU);
  };
  let A = a;
  let B: number;
  if (delta * delta > phi * phi + v) {
    B = Math.log(delta * delta - phi * phi - v);
  } else {
    let k = 1;
    while (f(a - k * TAU) < 0) k++;
    B = a - k * TAU;
  }
  let fA = f(A);
  let fB = f(B);
  for (let i = 0; Math.abs(B - A) > EPSILON && i < 100; i++) {
    const C = A + ((A - B) * fA) / (fB - fA);
    const fC = f(C);
    if (fC * fB <= 0) {
      A = B;
      fA = fB;
    } else {
      fA /= 2;
    }
    B = C;
    fB = fC;
  }
  const newSigma = Math.exp(A / 2);

  const phiStar = Math.sqrt(phi * phi + newSigma * newSigma);
  const newPhi = 1 / Math.sqrt(1 / (phiStar * phiStar) + 1 / v);
  const newMu = mu + newPhi * newPhi * gJ * (score - expected);

  return {
    rating: newMu * SCALE + 1500,
    rd: Math.min(MAX_RD, Math.max(MIN_RD, newPhi * SCALE)),
    volatility: newSigma,
  };
}

export function isProvisional(rd: number): boolean {
  return rd > PROVISIONAL_RD;
}

// "1532" or "1532?" for display.
export function ratingLabel(rating: number, rd: number): string {
  return `${Math.round(rating)}${isProvisional(rd) ? "?" : ""}`;
}

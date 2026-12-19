// Amsterdam / Schiphol airband channels for the ATC scanner.
//
// Sources (the LVNL eAIP, eaip.lvnl.nl, sits behind a bot check, so these are cross-checked Dutch listener lists
// that give both the published channel name and the actual carrier):
//   A = discriminator.nl "Luchtvaartfrequenties", versie 04-09-2023      https://www.discriminator.nl/files/luchtvaartfrequenties.pdf
//   B = vliegtuigenspotter.nl "Frequenties luchtvaart" (stated + actual)  https://vliegtuigenspotter.nl/spotters-info/frequenties-luchtvaart/
//   C = scannerforum.nl "Frequentielijst Amsterdam Airport Schiphol" (update 15-10-2026) https://www.scannerforum.nl/index.php?topic=10622.0
// Every entry below appears in at least two of A/B/C with the same role. Unverifiable or conflicting ones are left out
// (e.g. 119.905 "tower 06/24" only in C; Dutch Mil columns in A are ambiguous).
//
// 8.33 kHz mapping: pilots/ATC use the channel *name*; the carrier follows from it. Inside each 25 kHz block
// starting at b, names b+5, b+10, b+15 kHz map to carriers b, b+8.333, b+16.667 kHz (e.g. "135.110" → 135.108333,
// "121.560" → 121.558333, "118.280" → 118.275). Names on a 25 kHz boundary (e.g. "125.750") are legacy 25 kHz
// channel names and are the carrier itself.
export function carrierHz(name) {
  const khz = Math.round(parseFloat(name) * 1000);
  const r = khz % 25, b = khz - r;
  return r === 0 ? khz * 1000 : Math.round((b + ((r - 5) * 25) / 15) * 1000);
}

const A = 'https://www.discriminator.nl/files/luchtvaartfrequenties.pdf';
const B = 'https://vliegtuigenspotter.nl/spotters-info/frequenties-luchtvaart/';
const C = 'https://www.scannerforum.nl/index.php?topic=10622.0';
const ch = (name, label, role, src, extra = {}) => ({ name, hz: carrierHz(name), label, role, src, ...extra });

// Spans: every group fits within 2.1 MHz (backend requirement: ±1.05 MHz around one centre).
// Ordered by activity actually observed on the user's dongle: bursts at 130.950, 125.745≈125.750, 126.675, 134.370≈134.375
// (plus unlisted 130.800, 132.083, 128.158, 135.508, which the scanner will offer as 'discovered').
export const SPANS = [
  { id: 'south', name: 'Radar south & ATIS', note: 'Southern sector, spare arrival, ATIS', channels: [
    ch('130.955', 'Amsterdam Radar', 'Sector 3 · south inbound', [A, B, C]),
    ch('131.155', 'Schiphol Arrival', 'Arrivals (spare / discrete)', [A, B, C]),
    ch('131.355', 'Schiphol Ops Info', 'Expected runway combinations', [A, B, C], { continuous: true }),
    ch('132.980', 'Schiphol ATIS', 'Arrival information', [A, B, C], { continuous: true }),
  ] },
  { id: 'west', name: 'Radar west & south', note: 'North Sea and south-west sectors', channels: [
    ch('123.705', 'Amsterdam Radar', 'Sector 5 · north-west', [A, B, C]),
    ch('123.855', 'Amsterdam Radar', 'Sector 3 · south', [A, B, C]),
    ch('124.880', 'Amsterdam Radar', 'Sector 2 · east outbound', [A, B, C]),
    ch('125.750', 'Amsterdam Radar', 'Sector 4 · south-west', [A, B, C]),
  ] },
  { id: 'arr', name: 'Arrivals & Radar east', note: 'Second arrival position and eastern sectors', channels: [
    ch('126.680', 'Schiphol Arrival', 'Arrivals (secondary)', [A, B, C]),
    ch('127.780', 'Amsterdam Radar', 'Arrivals via RIVER holding', [A, B, C]),
    ch('128.580', 'Amsterdam Radar', 'Sector 2 · east inbound', [A, B, C]),
  ] },
  { id: 'north', name: 'Radar north & Kaagbaan', note: 'Northern sector and runway 06/24 tower', channels: [
    ch('134.380', 'Amsterdam Radar', 'Sector 1 · north', [A, B, C]),
    ch('135.110', 'Schiphol Tower', 'Runway 06/24 · Kaagbaan', [A, B]),
  ] },
  { id: 'twr', name: 'Schiphol Tower & Approach', note: 'Runway towers, arrivals and TMA approach', channels: [
    ch('118.080', 'Schiphol Approach', 'Approach / departure (secondary)', [A, B, C]),
    ch('118.105', 'Schiphol Tower', 'Runway 18C/36C · Zwanenburgbaan', [A, B, C]),
    ch('118.280', 'Schiphol Tower', 'Runway 18R/36L · Polderbaan', [A, B, C]),
    ch('118.405', 'Schiphol Arrival', 'Arrivals (primary)', [A, B, C]),
    ch('118.805', 'Amsterdam Radar', 'Arrivals via SUGOL holding', [A, B, C]),
    ch('118.955', 'Schiphol Tower', 'Tower back-up', [A, C]),
    ch('119.055', 'Schiphol Approach', 'Approach / departure TMA east', [A, B, C]),
    ch('119.230', 'Schiphol Tower', 'Primary · 18L/36R Aalsmeerbaan, 04/22', [A, B, C]),
  ] },
  { id: 'gnd', name: 'Ground, Delivery & 121.5', note: 'Needs line of sight to the airport', channels: [
    ch('120.555', 'Amsterdam Radar', 'Arrivals via ARTIP holding', [A, B, C]),
    ch('121.205', 'Schiphol Approach', 'Approach / departure TMA west', [A, B, C]),
    ch('121.500', 'Emergency', 'International distress (guard)', [A, B, C]),
    ch('121.560', 'Schiphol Ground', 'Polderbaan / runway 18R', [A, B, C]),
    ch('121.655', 'Schiphol Planner', 'Outbound planner', [A, B, C]),
    ch('121.705', 'Schiphol Ground', 'Ground south', [A, B, C]),
    ch('121.805', 'Schiphol Ground', 'Ground north & east', [A, B, C]),
    ch('121.905', 'Schiphol Ground', 'Ground west / centre', [A, B, C]),
    ch('121.980', 'Schiphol Delivery', 'Clearance delivery', [A, B, C]),
    ch('122.205', 'Schiphol ATIS', 'Departure information', [A, B, C], { continuous: true }),
  ] },
];

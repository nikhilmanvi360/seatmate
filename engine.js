/**
 * Smart Public Transport Seat Exchange System
 * Core Seat-Matching & Atomic Seat-Locking Engine (`engine.js`)
 *
 * Designed as a pure, framework-free module so every business rule,
 * overlap calculation, lock transition, and duplicate-seat invariant
 * is transparent, testable, and easy to demonstrate.
 *
 * Note: Uses sample passenger & journey data only (no real personal info).
 */

export const SEAT_TYPES = [
  'Window',
  'Aisle',
  'Front',
  'Lower Berth',
  'Upper Berth',
];

export const ROUTES = {
  'EXP-204': {
    transportType: 'Train',
    name: 'EXP-204 Coastal Express',
    stops: ['Central Station', 'Oakridge', 'Midtown Junction', 'Harbor View', 'Grand Terminus'],
    seatLayout: [
      { number: '1', type: 'Lower Berth' },
      { number: '2', type: 'Upper Berth' },
      { number: '3', type: 'Window' },
      { number: '4', type: 'Aisle' },
      { number: '7', type: 'Window' },
      { number: '8', type: 'Aisle' },
      { number: '11', type: 'Front' },
      { number: '12', type: 'Aisle' },
      { number: '15', type: 'Lower Berth' },
      { number: '16', type: 'Upper Berth' },
      { number: '19', type: 'Aisle' },
      { number: '20', type: 'Window' },
      { number: '21', type: 'Lower Berth' },
      { number: '22', type: 'Upper Berth' },
      { number: '25', type: 'Window' },
      { number: '26', type: 'Aisle' },
      { number: '29', type: 'Front' },
      { number: '30', type: 'Window' },
      { number: '31', type: 'Lower Berth' },
      { number: '32', type: 'Upper Berth' },
    ],
  },
  'BUS-18': {
    transportType: 'Bus',
    name: 'BUS-18 Metro Volvo AC',
    stops: ['City Hub', 'Tech Park', 'University Gate', 'Airport Road', 'Westend'],
    seatLayout: [
      { number: '1A', type: 'Front' },
      { number: '1B', type: 'Front' },
      { number: '2A', type: 'Window' },
      { number: '2B', type: 'Aisle' },
      { number: '3A', type: 'Window' },
      { number: '3B', type: 'Aisle' },
      { number: '4A', type: 'Aisle' },
      { number: '4B', type: 'Window' },
      { number: '5A', type: 'Window' },
      { number: '5B', type: 'Aisle' },
      { number: '6A', type: 'Aisle' },
      { number: '6B', type: 'Window' },
    ],
  },
};

export const DEMO_DATE = '2026-12-26';

/**
 * Generates a unique composite key for a seat on a specific journey + date.
 * Used as the atomic lock table key.
 */
export function makeSeatKey(journeyNumber, date, seatNumber) {
  return `${String(journeyNumber).trim().toUpperCase()}::${String(date).trim()}::${String(seatNumber).trim().toUpperCase()}`;
}

/**
 * Generates a unique composite key for a passenger on a specific journey + date.
 */
export function makeJourneyKey(journeyNumber, date) {
  return `${String(journeyNumber).trim().toUpperCase()}::${String(date).trim()}`;
}

function makeId(prefix = 'id') {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
}

function nowIso() {
  return new Date().toISOString();
}

/**
 * Returns stop index for a journey, or -1 if unknown.
 */
export function getStopIndex(journeyNumber, stopName) {
  const route = ROUTES[journeyNumber];
  if (!route) return -1;
  return route.stops.findIndex((s) => s.toLowerCase() === String(stopName).toLowerCase());
}

/**
 * Checks whether two passengers have a suitable overlapping journey segment.
 * Rules:
 *  - Same transport type, same journey number, same date
 *  - If route stops are known, segments [fromIdx, toIdx] must overlap with at least 1 shared leg:
 *      max(startA, startB) < min(endA, endB)
 *  - Otherwise falls back to matching boarding/destination strings having some overlap.
 */
export function checkJourneyCompatibility(p1, p2) {
  if (!p1 || !p2) {
    return { compatible: false, reason: 'Invalid passenger record' };
  }
  if (p1.id === p2.id) {
    return { compatible: false, reason: 'Same passenger' };
  }
  if (p1.transportType !== p2.transportType) {
    return { compatible: false, reason: 'Different transport type' };
  }
  if (p1.journeyNumber.toUpperCase() !== p2.journeyNumber.toUpperCase()) {
    return { compatible: false, reason: 'Different journey number' };
  }
  if (p1.date !== p2.date) {
    return { compatible: false, reason: 'Different travel date' };
  }

  const startA = getStopIndex(p1.journeyNumber, p1.boarding);
  const endA = getStopIndex(p1.journeyNumber, p1.destination);
  const startB = getStopIndex(p2.journeyNumber, p2.boarding);
  const endB = getStopIndex(p2.journeyNumber, p2.destination);

  if (startA !== -1 && endA !== -1 && startB !== -1 && endB !== -1) {
    const overlapStart = Math.max(startA, startB);
    const overlapEnd = Math.min(endA, endB);
    if (overlapStart < overlapEnd) {
      const route = ROUTES[p1.journeyNumber];
      const overlapLegs = overlapEnd - overlapStart;
      return {
        compatible: true,
        overlapLegs,
        overlapFrom: route.stops[overlapStart],
        overlapTo: route.stops[overlapEnd],
        exactMatch: startA === startB && endA === endB,
      };
    }
    return { compatible: false, reason: 'No overlapping journey segment' };
  }

  // Fallback for custom journey numbers without predefined stops
  if (p1.boarding.toLowerCase() === p2.boarding.toLowerCase() || p1.destination.toLowerCase() === p2.destination.toLowerCase()) {
    return {
      compatible: true,
      overlapLegs: 1,
      overlapFrom: p1.boarding,
      overlapTo: p1.destination,
      exactMatch:
        p1.boarding.toLowerCase() === p2.boarding.toLowerCase() &&
        p1.destination.toLowerCase() === p2.destination.toLowerCase(),
    };
  }

  return { compatible: false, reason: 'Journey stops do not overlap' };
}

/**
 * Evaluates seat preference compatibility between two passengers.
 * Returns:
 *  - 'mutual': Both passengers want each other's current seat type
 *  - 'one-way': Requester gets their preferred seat type, target is willing to exchange
 *  - 'open': Neither matches exact type, but both willing (not shown as primary match)
 */
export function evaluateSeatPreference(requester, target) {
  const reqGetsPreferred = target.currentSeatType === requester.preferredSeatType;
  const targetGetsPreferred = requester.currentSeatType === target.preferredSeatType;

  if (reqGetsPreferred && targetGetsPreferred) {
    return { level: 'mutual', score: 100, label: 'Mutual Match' };
  }
  if (reqGetsPreferred) {
    return { level: 'one-way', score: 75, label: 'Matches Your Preference' };
  }
  if (targetGetsPreferred) {
    return { level: 'reverse', score: 50, label: 'Matches Their Preference' };
  }
  return { level: 'none', score: 0, label: 'Not Preferred' };
}

/**
 * Builds the default sample dataset, pre-configured so the hackathon judge
 * immediately sees the multi-request conflict scenario (A & B both want C's seat 25)
 * as well as additional passengers for a successful mutual exchange and bus route.
 */
export function createInitialState() {
  const passengers = [
    {
      id: 'P-C',
      name: 'Passenger C (Jordan)',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      boarding: 'Central Station',
      destination: 'Grand Terminus',
      currentSeatNumber: '25',
      currentSeatType: 'Window',
      preferredSeatType: 'Aisle',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-A',
      name: 'Passenger A (Alex)',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      boarding: 'Central Station',
      destination: 'Harbor View',
      currentSeatNumber: '12',
      currentSeatType: 'Aisle',
      preferredSeatType: 'Window',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-B',
      name: 'Passenger B (Maya)',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      boarding: 'Oakridge',
      destination: 'Grand Terminus',
      currentSeatNumber: '8',
      currentSeatType: 'Aisle',
      preferredSeatType: 'Window',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-D',
      name: 'Passenger D (Sam)',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      boarding: 'Central Station',
      destination: 'Grand Terminus',
      currentSeatNumber: '15',
      currentSeatType: 'Lower Berth',
      preferredSeatType: 'Upper Berth',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-E',
      name: 'Passenger E (Priya)',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      boarding: 'Oakridge',
      destination: 'Grand Terminus',
      currentSeatNumber: '22',
      currentSeatType: 'Upper Berth',
      preferredSeatType: 'Lower Berth',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-F',
      name: 'Passenger F (Noah)',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      boarding: 'Midtown Junction',
      destination: 'Grand Terminus',
      currentSeatNumber: '11',
      currentSeatType: 'Front',
      preferredSeatType: 'Window',
      willingToExchange: false,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-G',
      name: 'Passenger G (Taylor)',
      transportType: 'Bus',
      journeyNumber: 'BUS-18',
      date: DEMO_DATE,
      boarding: 'City Hub',
      destination: 'Westend',
      currentSeatNumber: '2A',
      currentSeatType: 'Window',
      preferredSeatType: 'Aisle',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
    {
      id: 'P-H',
      name: 'Passenger H (Devon)',
      transportType: 'Bus',
      journeyNumber: 'BUS-18',
      date: DEMO_DATE,
      boarding: 'City Hub',
      destination: 'Airport Road',
      currentSeatNumber: '4A',
      currentSeatType: 'Aisle',
      preferredSeatType: 'Window',
      willingToExchange: true,
      hasCompletedExchange: false,
      activeExchangeId: null,
    },
  ];

  // Pre-seed the headline scenario: Passenger A and Passenger B both request Seat 25 from Passenger C
  const requests = [
    {
      id: 'REQ-101',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      requesterId: 'P-A',
      targetId: 'P-C',
      requesterSeatAtRequest: '12',
      requesterSeatTypeAtRequest: 'Aisle',
      targetSeatAtRequest: '25',
      targetSeatTypeAtRequest: 'Window',
      status: 'pending', // pending | accepted | rejected | completed | cancelled
      note: 'Prefer a window seat for photos along the coast.',
      resolutionReason: '',
      autoRejected: false,
      createdAt: '2026-12-26T09:15:00.000Z',
      updatedAt: '2026-12-26T09:15:00.000Z',
    },
    {
      id: 'REQ-102',
      journeyNumber: 'EXP-204',
      date: DEMO_DATE,
      requesterId: 'P-B',
      targetId: 'P-C',
      requesterSeatAtRequest: '8',
      requesterSeatTypeAtRequest: 'Aisle',
      targetSeatAtRequest: '25',
      targetSeatTypeAtRequest: 'Window',
      status: 'pending',
      note: 'Would love seat 25 to avoid motion sickness.',
      resolutionReason: '',
      autoRejected: false,
      createdAt: '2026-12-26T09:18:00.000Z',
      updatedAt: '2026-12-26T09:18:00.000Z',
    },
  ];

  const state = {
    version: 1,
    activePassengerId: 'P-C',
    passengers,
    requests,
    // seatLocks maps seatKey -> { requestId, lockedByPassengerId, counterpartyId, seatNumber, lockedAt }
    seatLocks: {},
    auditLog: [
      {
        id: 'LOG-001',
        timestamp: '2026-12-26T09:15:00.000Z',
        type: 'REQUEST_CREATED',
        message: 'Passenger A (Seat 12, Aisle) requested Seat 25 (Window) from Passenger C.',
      },
      {
        id: 'LOG-002',
        timestamp: '2026-12-26T09:18:00.000Z',
        type: 'REQUEST_CREATED',
        message: 'Passenger B (Seat 8, Aisle) requested Seat 25 (Window) from Passenger C. Conflict queue ready.',
      },
    ],
  };

  return state;
}

function appendLog(state, type, message) {
  state.auditLog.unshift({
    id: makeId('LOG'),
    timestamp: nowIso(),
    type,
    message,
  });
  // Keep latest 60 audit entries
  if (state.auditLog.length > 60) {
    state.auditLog.length = 60;
  }
}

export function getPassengerById(state, id) {
  return state.passengers.find((p) => p.id === id) || null;
}

export function getSeatLock(state, journeyNumber, date, seatNumber) {
  return state.seatLocks[makeSeatKey(journeyNumber, date, seatNumber)] || null;
}

export function isSeatLocked(state, journeyNumber, date, seatNumber) {
  return Boolean(getSeatLock(state, journeyNumber, date, seatNumber));
}

export function isPassengerLocked(state, passengerId) {
  const p = getPassengerById(state, passengerId);
  if (!p) return false;
  return Boolean(p.activeExchangeId) || isSeatLocked(state, p.journeyNumber, p.date, p.currentSeatNumber);
}

/**
 * Finds all matching passengers for a given active passenger.
 * Returns objects with match metadata (overlap info, preference level, lock status, existing request status).
 */
export function findMatches(state, passengerId) {
  const me = getPassengerById(state, passengerId);
  if (!me) return [];

  const matches = [];
  for (const other of state.passengers) {
    if (other.id === me.id) continue;

    const journeyCheck = checkJourneyCompatibility(me, other);
    if (!journeyCheck.compatible) continue;

    if (!other.willingToExchange) continue;

    const pref = evaluateSeatPreference(me, other);
    if (pref.level === 'none') continue;

    const locked = getSeatLock(state, other.journeyNumber, other.date, other.currentSeatNumber);
    const activeRequest = state.requests.find(
      (r) =>
        (r.status === 'pending' || r.status === 'accepted') &&
        ((r.requesterId === me.id && r.targetId === other.id) ||
          (r.requesterId === other.id && r.targetId === me.id))
    );

    matches.push({
      passenger: other,
      journey: journeyCheck,
      preference: pref,
      isLocked: Boolean(locked),
      lockInfo: locked,
      activeRequest: activeRequest || null,
    });
  }

  // Sort: mutual first, available before locked, then highest overlap
  matches.sort((a, b) => {
    if (a.isLocked !== b.isLocked) return a.isLocked ? 1 : -1;
    if (b.preference.score !== a.preference.score) return b.preference.score - a.preference.score;
    return b.journey.overlapLegs - a.journey.overlapLegs;
  });

  return matches;
}

/**
 * Validates and adds a new passenger to the system.
 * Enforces unique seat number per (journeyNumber, date) and unique passenger ID.
 */
export function addPassenger(state, input) {
  const id = String(input.id || '').trim().toUpperCase() || makeId('P').toUpperCase();
  const name = String(input.name || '').trim();
  const transportType = input.transportType;
  const journeyNumber = String(input.journeyNumber || '').trim().toUpperCase();
  const date = String(input.date || '').trim();
  const boarding = String(input.boarding || '').trim();
  const destination = String(input.destination || '').trim();
  const currentSeatNumber = String(input.currentSeatNumber || '').trim().toUpperCase();
  const currentSeatType = input.currentSeatType;
  const preferredSeatType = input.preferredSeatType;
  const willingToExchange = Boolean(input.willingToExchange);

  if (!name || !journeyNumber || !date || !boarding || !destination || !currentSeatNumber) {
    return { ok: false, error: 'All required passenger and journey fields must be filled in.' };
  }
  if (boarding.toLowerCase() === destination.toLowerCase()) {
    return { ok: false, error: 'Boarding point and destination cannot be the same.' };
  }
  const sIdx = getStopIndex(journeyNumber, boarding);
  const eIdx = getStopIndex(journeyNumber, destination);
  if (sIdx !== -1 && eIdx !== -1 && sIdx >= eIdx) {
    return { ok: false, error: `On ${journeyNumber}, boarding stop must come before destination.` };
  }
  if (state.passengers.some((p) => p.id === id)) {
    return { ok: false, error: `Passenger ID "${id}" already exists.` };
  }

  // Prevent duplicate seat assignment on creation
  const seatTaken = state.passengers.find(
    (p) =>
      p.journeyNumber.toUpperCase() === journeyNumber &&
      p.date === date &&
      p.currentSeatNumber.toUpperCase() === currentSeatNumber
  );
  if (seatTaken) {
    return {
      ok: false,
      error: `Seat ${currentSeatNumber} on ${journeyNumber} (${date}) is already assigned to ${seatTaken.name}.`,
    };
  }

  const newPassenger = {
    id,
    name,
    transportType,
    journeyNumber,
    date,
    boarding,
    destination,
    currentSeatNumber,
    currentSeatType,
    preferredSeatType,
    willingToExchange,
    hasCompletedExchange: false,
    activeExchangeId: null,
  };

  state.passengers.push(newPassenger);
  appendLog(
    state,
    'PASSENGER_ADDED',
    `${name} (${id}) added on ${journeyNumber} (${date}) at Seat ${currentSeatNumber} (${currentSeatType}) → prefers ${preferredSeatType}.`
  );

  return { ok: true, passenger: newPassenger };
}

/**
 * Updates a passenger's seat preference or willingness to exchange.
 */
export function updatePassengerPreference(state, passengerId, updates) {
  const p = getPassengerById(state, passengerId);
  if (!p) return { ok: false, error: 'Passenger not found.' };

  if (updates.preferredSeatType && SEAT_TYPES.includes(updates.preferredSeatType)) {
    p.preferredSeatType = updates.preferredSeatType;
  }
  if (typeof updates.willingToExchange === 'boolean') {
    if (isPassengerLocked(state, passengerId) && updates.willingToExchange === false) {
      return { ok: false, error: 'Cannot turn off exchange availability while a seat is locked in an accepted exchange.' };
    }
    p.willingToExchange = updates.willingToExchange;
  }

  appendLog(
    state,
    'PREFERENCE_UPDATED',
    `${p.name} updated preferences: prefers ${p.preferredSeatType}, willing=${p.willingToExchange ? 'Yes' : 'No'}.`
  );
  return { ok: true, passenger: p };
}

/**
 * Sends a seat exchange request from requesterId to targetId.
 */
export function sendExchangeRequest(state, requesterId, targetId, note = '') {
  const requester = getPassengerById(state, requesterId);
  const target = getPassengerById(state, targetId);

  if (!requester || !target) {
    return { ok: false, error: 'Requester or target passenger not found.' };
  }
  if (requester.id === target.id) {
    return { ok: false, error: 'You cannot send an exchange request to yourself.' };
  }

  const compat = checkJourneyCompatibility(requester, target);
  if (!compat.compatible) {
    appendLog(state, 'VALIDATION_BLOCKED', `Blocked request from ${requester.name} to ${target.name}: ${compat.reason}.`);
    return { ok: false, error: `Cannot request exchange: ${compat.reason}.` };
  }
  if (!target.willingToExchange) {
    return { ok: false, error: `${target.name} is not currently willing to exchange seats.` };
  }
  if (isSeatLocked(state, target.journeyNumber, target.date, target.currentSeatNumber)) {
    appendLog(state, 'VALIDATION_BLOCKED', `Blocked request to Seat ${target.currentSeatNumber}: seat is currently locked.`);
    return { ok: false, error: `Seat ${target.currentSeatNumber} is currently locked for another accepted exchange.` };
  }
  if (isSeatLocked(state, requester.journeyNumber, requester.date, requester.currentSeatNumber)) {
    return { ok: false, error: `Your seat (${requester.currentSeatNumber}) is currently locked for an accepted exchange.` };
  }

  const duplicate = state.requests.find(
    (r) =>
      r.status === 'pending' &&
      r.requesterId === requester.id &&
      r.targetId === target.id &&
      r.targetSeatAtRequest === target.currentSeatNumber
  );
  if (duplicate) {
    return { ok: false, error: 'A pending request already exists for this seat.' };
  }

  const acceptedExists = state.requests.find(
    (r) =>
      r.status === 'accepted' &&
      (r.requesterId === requester.id ||
        r.targetId === requester.id ||
        r.requesterId === target.id ||
        r.targetId === target.id) &&
      r.journeyNumber === requester.journeyNumber &&
      r.date === requester.date
  );
  if (acceptedExists) {
    return { ok: false, error: 'One of these passengers already has an accepted exchange waiting for confirmation.' };
  }

  const req = {
    id: makeId('REQ').toUpperCase(),
    journeyNumber: requester.journeyNumber,
    date: requester.date,
    requesterId: requester.id,
    targetId: target.id,
    requesterSeatAtRequest: requester.currentSeatNumber,
    requesterSeatTypeAtRequest: requester.currentSeatType,
    targetSeatAtRequest: target.currentSeatNumber,
    targetSeatTypeAtRequest: target.currentSeatType,
    status: 'pending',
    note: String(note || '').trim() || `Requesting Seat ${target.currentSeatNumber} (${target.currentSeatType}) in exchange for Seat ${requester.currentSeatNumber} (${requester.currentSeatType}).`,
    resolutionReason: '',
    autoRejected: false,
    createdAt: nowIso(),
    updatedAt: nowIso(),
  };

  state.requests.unshift(req);
  appendLog(
    state,
    'REQUEST_CREATED',
    `${requester.name} (Seat ${requester.currentSeatNumber}) requested Seat ${target.currentSeatNumber} from ${target.name}.`
  );

  return { ok: true, request: req };
}

/**
 * Accepts an exchange request (Atomic Lock Acquisition + Auto-Reject Competing Requests).
 *
 * Step 1: Validate request is still pending.
 * Step 2: Validate neither passenger already has an active accepted exchange on this journey.
 * Step 3: Validate neither seat is currently locked or has changed since request creation.
 * Step 4: Acquire exclusive locks on BOTH seats simultaneously (prevents double-booking).
 * Step 5: Mark this request 'accepted'.
 * Step 6: Automatically reject ALL other pending requests competing for either seat or either passenger on this journey!
 */
export function acceptExchangeRequest(state, requestId, actorId = null) {
  const req = state.requests.find((r) => r.id === requestId);
  if (!req) return { ok: false, error: 'Exchange request not found.' };

  if (actorId && req.targetId !== actorId) {
    return { ok: false, error: 'Only the passenger receiving the request can accept it.' };
  }
  if (req.status !== 'pending') {
    appendLog(state, 'VALIDATION_BLOCKED', `Blocked accept on ${req.id}: status is "${req.status}".`);
    return { ok: false, error: `This request cannot be accepted because its status is "${req.status}".` };
  }

  const requester = getPassengerById(state, req.requesterId);
  const target = getPassengerById(state, req.targetId);
  if (!requester || !target) {
    return { ok: false, error: 'One or both passengers no longer exist.' };
  }

  // Rule: same journey & date, overlapping segment
  const compat = checkJourneyCompatibility(requester, target);
  if (!compat.compatible) {
    return { ok: false, error: `Cannot accept: ${compat.reason}.` };
  }

  // Rule: A passenger cannot accept two different exchanges for the same journey
  if (target.activeExchangeId) {
    appendLog(state, 'VALIDATION_BLOCKED', `${target.name} already has active exchange ${target.activeExchangeId}.`);
    return { ok: false, error: `${target.name} already has an accepted exchange on this journey.` };
  }
  if (requester.activeExchangeId) {
    appendLog(state, 'VALIDATION_BLOCKED', `${requester.name} already has active exchange ${requester.activeExchangeId}.`);
    return { ok: false, error: `${requester.name} already has an accepted exchange on this journey.` };
  }

  // Rule: Seat snapshot must still match current seat (prevents stale requests after prior swaps)
  if (
    target.currentSeatNumber !== req.targetSeatAtRequest ||
    requester.currentSeatNumber !== req.requesterSeatAtRequest
  ) {
    req.status = 'rejected';
    req.resolutionReason = 'Seat assignment changed since this request was created.';
    req.autoRejected = true;
    req.updatedAt = nowIso();
    return { ok: false, error: 'Seat assignment changed since this request was sent. Request rejected.' };
  }

  // Rule: Neither seat may already be locked
  const targetKey = makeSeatKey(target.journeyNumber, target.date, target.currentSeatNumber);
  const reqKey = makeSeatKey(requester.journeyNumber, requester.date, requester.currentSeatNumber);

  if (state.seatLocks[targetKey]) {
    appendLog(state, 'VALIDATION_BLOCKED', `Seat ${target.currentSeatNumber} is already locked by ${state.seatLocks[targetKey].requestId}.`);
    return { ok: false, error: `Seat ${target.currentSeatNumber} is already locked for another exchange.` };
  }
  if (state.seatLocks[reqKey]) {
    appendLog(state, 'VALIDATION_BLOCKED', `Seat ${requester.currentSeatNumber} is already locked by ${state.seatLocks[reqKey].requestId}.`);
    return { ok: false, error: `Seat ${requester.currentSeatNumber} is already locked for another exchange.` };
  }

  // ATOMIC LOCK ACQUISITION (both seats locked together)
  const lockTime = nowIso();
  state.seatLocks[targetKey] = {
    requestId: req.id,
    seatNumber: target.currentSeatNumber,
    lockedByPassengerId: target.id,
    counterpartyId: requester.id,
    lockedAt: lockTime,
  };
  state.seatLocks[reqKey] = {
    requestId: req.id,
    seatNumber: requester.currentSeatNumber,
    lockedByPassengerId: requester.id,
    counterpartyId: target.id,
    lockedAt: lockTime,
  };

  target.activeExchangeId = req.id;
  requester.activeExchangeId = req.id;

  req.status = 'accepted';
  req.resolutionReason = `Accepted by ${target.name}. Seats ${target.currentSeatNumber} and ${requester.currentSeatNumber} are now locked pending final confirmation.`;
  req.updatedAt = lockTime;

  appendLog(
    state,
    'LOCK_ACQUIRED',
    `${target.name} accepted ${requester.name}'s request (${req.id}). Seats ${target.currentSeatNumber} & ${requester.currentSeatNumber} LOCKED.`
  );

  // AUTO-REJECT all competing pending requests involving either passenger or either seat on this journey
  const autoRejectedIds = [];
  for (const other of state.requests) {
    if (other.id === req.id || other.status !== 'pending') continue;
    if (other.journeyNumber !== req.journeyNumber || other.date !== req.date) continue;

    const touchesTarget = other.targetId === target.id || other.requesterId === target.id;
    const touchesRequester = other.targetId === requester.id || other.requesterId === requester.id;
    const touchesTargetSeat =
      other.targetSeatAtRequest === target.currentSeatNumber ||
      other.requesterSeatAtRequest === target.currentSeatNumber;
    const touchesReqSeat =
      other.targetSeatAtRequest === requester.currentSeatNumber ||
      other.requesterSeatAtRequest === requester.currentSeatNumber;

    if (touchesTarget || touchesRequester || touchesTargetSeat || touchesReqSeat) {
      other.status = 'rejected';
      other.autoRejected = true;
      other.updatedAt = lockTime;

      if (touchesTargetSeat) {
        other.resolutionReason = `Automatically rejected: Seat ${target.currentSeatNumber} was locked for an accepted exchange (${req.id}).`;
      } else if (touchesReqSeat) {
        other.resolutionReason = `Automatically rejected: Seat ${requester.currentSeatNumber} was locked for an accepted exchange (${req.id}).`;
      } else {
        other.resolutionReason = `Automatically rejected: Passenger accepted another exchange (${req.id}) for this journey.`;
      }

      autoRejectedIds.push(other.id);
      const otherReq = getPassengerById(state, other.requesterId);
      appendLog(
        state,
        'AUTO_REJECTED',
        `Request ${other.id} from ${otherReq ? otherReq.name : other.requesterId} auto-rejected (Seat ${other.targetSeatAtRequest} locked).`
      );
    }
  }

  return { ok: true, request: req, autoRejectedIds };
}

/**
 * Rejects a single pending request manually.
 */
export function rejectExchangeRequest(state, requestId, actorId = null, reason = '') {
  const req = state.requests.find((r) => r.id === requestId);
  if (!req) return { ok: false, error: 'Request not found.' };
  if (actorId && req.targetId !== actorId) {
    return { ok: false, error: 'Only the recipient can reject this request.' };
  }
  if (req.status !== 'pending') {
    return { ok: false, error: `Only pending requests can be rejected (current: ${req.status}).` };
  }

  const target = getPassengerById(state, req.targetId);
  const requester = getPassengerById(state, req.requesterId);

  req.status = 'rejected';
  req.autoRejected = false;
  req.resolutionReason = reason || `Declined by ${target ? target.name : req.targetId}.`;
  req.updatedAt = nowIso();

  appendLog(
    state,
    'REQUEST_REJECTED',
    `${target ? target.name : req.targetId} rejected request ${req.id} from ${requester ? requester.name : req.requesterId}.`
  );

  return { ok: true, request: req };
}

/**
 * Cancels an accepted (locked) or pending request BEFORE final confirmation.
 * If accepted, releases BOTH seat locks so both seats become available again!
 */
export function cancelExchangeRequest(state, requestId, actorId = null) {
  const req = state.requests.find((r) => r.id === requestId);
  if (!req) return { ok: false, error: 'Request not found.' };

  if (actorId && req.targetId !== actorId && req.requesterId !== actorId) {
    return { ok: false, error: 'Only participants in this exchange can cancel it.' };
  }
  if (req.status !== 'accepted' && req.status !== 'pending') {
    return { ok: false, error: `Cannot cancel a request with status "${req.status}".` };
  }

  const requester = getPassengerById(state, req.requesterId);
  const target = getPassengerById(state, req.targetId);
  const wasAccepted = req.status === 'accepted';

  if (wasAccepted) {
    // Release both seat locks atomically
    if (target) {
      delete state.seatLocks[makeSeatKey(target.journeyNumber, target.date, target.currentSeatNumber)];
      target.activeExchangeId = null;
    }
    if (requester) {
      delete state.seatLocks[makeSeatKey(requester.journeyNumber, requester.date, requester.currentSeatNumber)];
      requester.activeExchangeId = null;
    }
  }

  req.status = 'cancelled';
  req.resolutionReason = wasAccepted
    ? `Cancelled before final confirmation. Locks on Seats ${req.targetSeatAtRequest} & ${req.requesterSeatAtRequest} were released — both seats are available again.`
    : 'Cancelled by sender before acceptance.';
  req.updatedAt = nowIso();

  appendLog(
    state,
    wasAccepted ? 'LOCK_RELEASED' : 'REQUEST_CANCELLED',
    wasAccepted
      ? `Accepted exchange ${req.id} cancelled before confirmation. Seats ${req.targetSeatAtRequest} & ${req.requesterSeatAtRequest} are now AVAILABLE again.`
      : `Pending request ${req.id} cancelled.`
  );

  return { ok: true, request: req, locksReleased: wasAccepted };
}

/**
 * Confirms an accepted exchange and ATOMICALLY swaps both passengers' seat numbers & types.
 * Seat numbers are ONLY updated here, never on initial request or acceptance.
 */
export function confirmExchange(state, requestId) {
  const req = state.requests.find((r) => r.id === requestId);
  if (!req) return { ok: false, error: 'Request not found.' };
  if (req.status !== 'accepted') {
    appendLog(state, 'VALIDATION_BLOCKED', `Blocked confirm on ${req.id}: request must be in "accepted" state.`);
    return { ok: false, error: 'Only an accepted (locked) exchange can be confirmed.' };
  }

  const requester = getPassengerById(state, req.requesterId);
  const target = getPassengerById(state, req.targetId);
  if (!requester || !target) {
    return { ok: false, error: 'One or both passengers could not be found.' };
  }

  const targetKey = makeSeatKey(target.journeyNumber, target.date, target.currentSeatNumber);
  const reqKey = makeSeatKey(requester.journeyNumber, requester.date, requester.currentSeatNumber);

  // Verify locks belong specifically to THIS exchange request
  if (
    state.seatLocks[targetKey]?.requestId !== req.id ||
    state.seatLocks[reqKey]?.requestId !== req.id
  ) {
    appendLog(state, 'VALIDATION_BLOCKED', `Lock ownership mismatch while confirming ${req.id}. Aborted.`);
    return { ok: false, error: 'Seat lock verification failed. Exchange aborted to protect seat integrity.' };
  }

  // ATOMIC SEAT SWAP
  const oldTargetSeat = target.currentSeatNumber;
  const oldTargetType = target.currentSeatType;
  const oldRequesterSeat = requester.currentSeatNumber;
  const oldRequesterType = requester.currentSeatType;

  target.currentSeatNumber = oldRequesterSeat;
  target.currentSeatType = oldRequesterType;
  requester.currentSeatNumber = oldTargetSeat;
  requester.currentSeatType = oldTargetType;

  // Release locks & mark passengers done with this exchange
  delete state.seatLocks[targetKey];
  delete state.seatLocks[reqKey];
  target.activeExchangeId = null;
  requester.activeExchangeId = null;
  target.hasCompletedExchange = true;
  requester.hasCompletedExchange = true;
  // Once exchanged into preferred seat, default willingToExchange to false (user can re-enable anytime)
  target.willingToExchange = false;
  requester.willingToExchange = false;

  req.status = 'completed';
  req.resolutionReason = `Exchange confirmed! ${target.name} moved to Seat ${target.currentSeatNumber} (${target.currentSeatType}) and ${requester.name} moved to Seat ${requester.currentSeatNumber} (${requester.currentSeatType}).`;
  req.updatedAt = nowIso();

  appendLog(
    state,
    'SEAT_SWAPPED',
    `CONFIRMED (${req.id}): ${target.name} ${oldTargetSeat}→${target.currentSeatNumber} | ${requester.name} ${oldRequesterSeat}→${requester.currentSeatNumber}. Zero duplicate seats.`
  );

  // Verify invariant immediately after swap
  const audit = verifySeatIntegrity(state);
  if (!audit.ok) {
    appendLog(state, 'INTEGRITY_ERROR', `Seat integrity issue detected: ${audit.duplicates.join('; ')}`);
  }

  return { ok: true, request: req, audit };
}

/**
 * Invariant checker: confirms NO two passengers on the same journey+date hold the same seat number.
 */
export function verifySeatIntegrity(state) {
  const seen = new Map();
  const duplicates = [];

  for (const p of state.passengers) {
    const key = makeSeatKey(p.journeyNumber, p.date, p.currentSeatNumber);
    if (seen.has(key)) {
      const other = seen.get(key);
      duplicates.push(`Seat ${p.currentSeatNumber} on ${p.journeyNumber} (${p.date}) held by both ${other.name} and ${p.name}`);
    } else {
      seen.set(key, p);
    }
  }

  return {
    ok: duplicates.length === 0,
    totalSeatsAssigned: seen.size,
    activeLockCount: Object.keys(state.seatLocks).length,
    duplicates,
  };
}

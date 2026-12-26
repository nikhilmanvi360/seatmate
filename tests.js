/**
 * Automated Verification Suite for Seat-Matching & Atomic Seat-Locking Engine
 * Run with: node tests.js
 */
import assert from 'node:assert/strict';
import {
  createInitialState,
  findMatches,
  addPassenger,
  sendExchangeRequest,
  acceptExchangeRequest,
  rejectExchangeRequest,
  cancelExchangeRequest,
  confirmExchange,
  verifySeatIntegrity,
  isSeatLocked,
} from './engine.js';

function runTests() {
  let passed = 0;
  function test(name, fn) {
    fn();
    passed++;
    console.log(`  PASS  ${name}`);
  }

  console.log('\nRunning Smart Seat Exchange Engine Tests...\n');

  test('Initial state has zero duplicate seats and 2 competing requests for Seat 25', () => {
    const state = createInitialState();
    const audit = verifySeatIntegrity(state);
    assert.equal(audit.ok, true);
    assert.equal(audit.duplicates.length, 0);
    const pendingFor25 = state.requests.filter((r) => r.targetSeatAtRequest === '25' && r.status === 'pending');
    assert.equal(pendingFor25.length, 2);
  });

  test('Multi-request conflict: C accepts A → Seat 25 & 12 locked, B auto-rejected', () => {
    const state = createInitialState();
    const res = acceptExchangeRequest(state, 'REQ-101', 'P-C');
    assert.equal(res.ok, true);
    assert.deepEqual(res.autoRejectedIds, ['REQ-102']);

    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '25'), true);
    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '12'), true);

    const reqA = state.requests.find((r) => r.id === 'REQ-101');
    const reqB = state.requests.find((r) => r.id === 'REQ-102');
    assert.equal(reqA.status, 'accepted');
    assert.equal(reqB.status, 'rejected');
    assert.equal(reqB.autoRejected, true);

    // Seat numbers MUST NOT swap before final confirmation
    const pC = state.passengers.find((p) => p.id === 'P-C');
    const pA = state.passengers.find((p) => p.id === 'P-A');
    assert.equal(pC.currentSeatNumber, '25');
    assert.equal(pA.currentSeatNumber, '12');

    // Trying to accept B's request MUST fail
    const badAccept = acceptExchangeRequest(state, 'REQ-102', 'P-C');
    assert.equal(badAccept.ok, false);
  });

  test('Cancel before confirmation releases locks so Seat 25 becomes available again', () => {
    const state = createInitialState();
    acceptExchangeRequest(state, 'REQ-101', 'P-C');
    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '25'), true);

    const cancelRes = cancelExchangeRequest(state, 'REQ-101', 'P-C');
    assert.equal(cancelRes.ok, true);
    assert.equal(cancelRes.locksReleased, true);
    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '25'), false);
    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '12'), false);

    // Passenger B can now successfully request Seat 25 again
    const retryB = sendExchangeRequest(state, 'P-B', 'P-C', 'Retrying after cancellation');
    assert.equal(retryB.ok, true);
    const acceptB = acceptExchangeRequest(state, retryB.request.id, 'P-C');
    assert.equal(acceptB.ok, true);
  });

  test('Final confirmation atomically swaps seats and preserves zero duplicates', () => {
    const state = createInitialState();
    acceptExchangeRequest(state, 'REQ-101', 'P-C');
    const confirmRes = confirmExchange(state, 'REQ-101');
    assert.equal(confirmRes.ok, true);
    assert.equal(confirmRes.audit.ok, true);

    const pC = state.passengers.find((p) => p.id === 'P-C');
    const pA = state.passengers.find((p) => p.id === 'P-A');
    assert.equal(pC.currentSeatNumber, '12');
    assert.equal(pC.currentSeatType, 'Aisle');
    assert.equal(pA.currentSeatNumber, '25');
    assert.equal(pA.currentSeatType, 'Window');

    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '25'), false);
    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '12'), false);
    assert.equal(state.requests.find((r) => r.id === 'REQ-101').status, 'completed');
  });

  test('Cannot add passenger with duplicate seat on same journey and date', () => {
    const state = createInitialState();
    const res = addPassenger(state, {
      id: 'P-Z',
      name: 'Duplicate Seat Tester',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: '2026-12-26',
      boarding: 'Central Station',
      destination: 'Grand Terminus',
      currentSeatNumber: '25',
      currentSeatType: 'Window',
      preferredSeatType: 'Aisle',
      willingToExchange: true,
    });
    assert.equal(res.ok, false);
  });

  test('Cannot match or request passengers on different journeys or dates', () => {
    const state = createInitialState();
    const res = sendExchangeRequest(state, 'P-A', 'P-G'); // Train EXP-204 vs Bus BUS-18
    assert.equal(res.ok, false);

    const matchesA = findMatches(state, 'P-A');
    assert.equal(matchesA.some((m) => m.passenger.id === 'P-G'), false);
    assert.equal(matchesA.some((m) => m.passenger.id === 'P-C'), true);
  });

  test('Passenger cannot accept two different exchanges for the same journey', () => {
    const state = createInitialState();
    // D & E mutual match on EXP-204
    const reqDE = sendExchangeRequest(state, 'P-D', 'P-E');
    assert.equal(reqDE.ok, true);
    const acceptDE = acceptExchangeRequest(state, reqDE.request.id, 'P-E');
    assert.equal(acceptDE.ok, true);

    // P-C accepts P-A
    const acceptCA = acceptExchangeRequest(state, 'REQ-101', 'P-C');
    assert.equal(acceptCA.ok, true);

    // Trying to send request between locked passengers fails
    const blocked = sendExchangeRequest(state, 'P-D', 'P-C');
    assert.equal(blocked.ok, false);
  });

  test('Manual reject works without locking seats', () => {
    const state = createInitialState();
    const rej = rejectExchangeRequest(state, 'REQ-102', 'P-C', 'Not interested');
    assert.equal(rej.ok, true);
    assert.equal(isSeatLocked(state, 'EXP-204', '2026-12-26', '25'), false);
    assert.equal(state.requests.find((r) => r.id === 'REQ-101').status, 'pending');
  });

  test('Non-overlapping journey segments cannot exchange seats', () => {
    const state = createInitialState();
    const p1 = addPassenger(state, {
      id: 'P-SEG1',
      name: 'Early Rider',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: '2026-12-26',
      boarding: 'Central Station',
      destination: 'Oakridge',
      currentSeatNumber: '1',
      currentSeatType: 'Window',
      preferredSeatType: 'Aisle',
      willingToExchange: true,
    });
    const p2 = addPassenger(state, {
      id: 'P-SEG2',
      name: 'Late Rider',
      transportType: 'Train',
      journeyNumber: 'EXP-204',
      date: '2026-12-26',
      boarding: 'Harbor View',
      destination: 'Grand Terminus',
      currentSeatNumber: '2',
      currentSeatType: 'Aisle',
      preferredSeatType: 'Window',
      willingToExchange: true,
    });
    assert.equal(p1.ok, true);
    assert.equal(p2.ok, true);

    const blocked = sendExchangeRequest(state, 'P-SEG1', 'P-SEG2');
    assert.equal(blocked.ok, false);
  });

  console.log(`\nAll ${passed} tests passed!\n`);
}

runTests();

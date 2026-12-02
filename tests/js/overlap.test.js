'use strict';

/**
 * The builder and the clash matrix agree on what collides.
 *
 * `database/clashes.py` decides clashes for the explorer and `eventsCollide`
 * decides them in the builder. Both read tests/fixtures/overlap_cases.json
 * (Python in tests/test_clashes.py), so a page that calls two courses clear
 * while the builder flags them, or the reverse, fails a test in one suite.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { load } = require('./harness.js');

const eventsCollide = load('calendar-utils.js').get('eventsCollide');
const CASES = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', 'fixtures', 'overlap_cases.json'), 'utf8')
);

function event(side) {
  return { day: side.day, startTime: side.start, endTime: side.end, weeks: side.weeks };
}

for (const c of CASES) {
  test(`overlap fixture: ${c.name}`, () => {
    assert.strictEqual(eventsCollide(event(c.a), event(c.b)), c.collide);
    assert.strictEqual(eventsCollide(event(c.b), event(c.a)), c.collide);
  });
}

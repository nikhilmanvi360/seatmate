-- =============================================================================
-- Seatmate — Seed Default Transit Services into Supabase
-- Run this AFTER supabase/schema.sql in the Supabase SQL Editor.
-- =============================================================================

INSERT INTO services (id, operator, transport_type, service_number, name, ordered_stops, seat_layout, source)
VALUES
(
  'EXP-204',
  'National Rail',
  'Train',
  'EXP-204',
  'EXP-204 Coastal Express',
  '["Central Station","Oakridge","Midtown Junction","Harbor View","Grand Terminus"]'::jsonb,
  '[
    {"number":"1","type":"Lower Berth"},{"number":"2","type":"Upper Berth"},
    {"number":"3","type":"Window"},{"number":"4","type":"Aisle"},
    {"number":"7","type":"Window"},{"number":"8","type":"Aisle"},
    {"number":"11","type":"Front"},{"number":"12","type":"Aisle"},
    {"number":"15","type":"Lower Berth"},{"number":"16","type":"Upper Berth"},
    {"number":"19","type":"Aisle"},{"number":"20","type":"Window"},
    {"number":"21","type":"Lower Berth"},{"number":"22","type":"Upper Berth"},
    {"number":"25","type":"Window"},{"number":"26","type":"Aisle"},
    {"number":"29","type":"Front"},{"number":"30","type":"Window"},
    {"number":"31","type":"Lower Berth"},{"number":"32","type":"Upper Berth"}
  ]'::jsonb,
  'app_managed'
),
(
  'SH-12002',
  'National Rail',
  'Train',
  'SH-12002',
  'SH-12002 Shatabdi Express',
  '["New Delhi","Agra Cantt","Gwalior","Jhansi","Bhopal"]'::jsonb,
  '[
    {"number":"1","type":"Window"},{"number":"2","type":"Aisle"},
    {"number":"3","type":"Aisle"},{"number":"4","type":"Window"},
    {"number":"5","type":"Window"},{"number":"6","type":"Aisle"},
    {"number":"7","type":"Aisle"},{"number":"8","type":"Window"},
    {"number":"9","type":"Front"},{"number":"10","type":"Front"},
    {"number":"11","type":"Window"},{"number":"12","type":"Aisle"},
    {"number":"25","type":"Window"},{"number":"26","type":"Aisle"}
  ]'::jsonb,
  'app_managed'
),
(
  'BUS-18',
  'Metro Express Lines',
  'Bus',
  'BUS-18',
  'BUS-18 Volvo AC Sleeper',
  '["City Hub","Tech Park","University Gate","Airport Road","Westend"]'::jsonb,
  '[
    {"number":"1","type":"Front"},{"number":"2","type":"Front"},{"number":"3","type":"Front"},{"number":"4","type":"Front"},
    {"number":"5","type":"Window"},{"number":"6","type":"Aisle"},{"number":"7","type":"Aisle"},{"number":"8","type":"Window"},
    {"number":"9","type":"Window"},{"number":"10","type":"Aisle"},{"number":"11","type":"Aisle"},{"number":"12","type":"Window"},
    {"number":"13","type":"Window"},{"number":"14","type":"Aisle"},{"number":"15","type":"Aisle"},{"number":"16","type":"Window"},
    {"number":"17","type":"Window"},{"number":"18","type":"Aisle"},{"number":"19","type":"Aisle"},{"number":"20","type":"Window"},
    {"number":"21","type":"Window"},{"number":"22","type":"Aisle"},{"number":"23","type":"Aisle"},{"number":"24","type":"Window"},
    {"number":"25","type":"Window"},{"number":"26","type":"Aisle"},{"number":"27","type":"Aisle"},{"number":"28","type":"Window"},
    {"number":"29","type":"Window"},{"number":"30","type":"Aisle"},{"number":"31","type":"Aisle"},{"number":"32","type":"Window"},
    {"number":"33","type":"Window"},{"number":"34","type":"Aisle"},{"number":"35","type":"Aisle"},{"number":"36","type":"Window"},
    {"number":"37","type":"Window"},{"number":"38","type":"Aisle"},{"number":"39","type":"Aisle"},{"number":"40","type":"Window"},
    {"number":"41","type":"Window"},{"number":"42","type":"Aisle"},{"number":"43","type":"Aisle"},{"number":"44","type":"Aisle"},{"number":"45","type":"Window"}
  ]'::jsonb,
  'app_managed'
)
ON CONFLICT (id) DO NOTHING;

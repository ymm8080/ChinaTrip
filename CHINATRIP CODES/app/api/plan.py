import re

path = r"D:/CHINATRIP/CHINATRIP CODES/app/api/plan.py"
with open(path, "r", encoding="utf-8") as f:
    content = f.read()

# Find and replace the first occurrence of _plan_turn_body call at line 4153 (departure-edit path)
# The pattern: "    return _plan_turn_body(session, reply, None, _r87_guard=False)"
# We need to only replace the one in the departure-edit context

pattern = "    return _plan_turn_body(session, reply, None, _r87_guard=False)"
matches = [(m.start(), m.end()) for m in re.finditer(re.escape(pattern), content)]
print(f"Found {len(matches)} matches")

# Replace only the first occurrence (index 0 = line 4153 departure-edit path)
if matches:
    idx = matches[0][0]
    new_text = (
        content[:idx]
        + "    return _plan_turn_body(session, reply, None, _r87_guard=False)"
        + content[idx + len(pattern) :]
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_text)
    print(f"Replaced first occurrence at position {idx}")
else:
    print("Pattern not found")

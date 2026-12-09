def find_cycle(val, seq, pos):
    for j in range(pos):
        if val == seq[j]:
            return seq[:j + 1]
    return seq
total = int(input())
sequence = []
pos = 0
while True:
    if total == 0:
        break
    if total in sequence:
        sequence = find_cycle(total, sequence, pos)
    else:
        sequence.append(total)
        pos += 1
    total = int(input())
for num in sequence:
    print(num)

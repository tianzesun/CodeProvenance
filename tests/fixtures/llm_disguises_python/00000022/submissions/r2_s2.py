def solve():
    _ = input()
    count = 0
    bad = 0
    a, b, c, d, e = map(int, input().split())
    _ = input()
    line = input()
    while line != '-1':
        count += 1
        f, g, h, i, j = map(int, line.split())
        if a > h:
            bad += 1
        elif c > i:
            bad += 1
        elif e > j:
            bad += 1
        line = input()
    print(count - bad)
solve()

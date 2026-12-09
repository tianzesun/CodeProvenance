def solve():
    count = 0
    _ = input()
    limits = list(map(int, input().split()))
    min_len, max_len, min_cyl, max_cyl, min_h = limits
    _, _ = map(int, input().split())
    data = input().split()
    while data[0] != '-1':
        e1, e2, l, c, h = map(int, data[:5])
        if l >= min_len and c >= min_cyl and (h >= min_h):
            count += 1
        data = input().split()
    return count
print(solve())

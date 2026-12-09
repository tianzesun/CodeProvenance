def main():
    L0 = int(input())
    a, b, c, d, e = map(int, input().split())
    s, t = input().split()
    count = 0
    for line in iter(input, '-1'):
        p1, p2, x, y, z = line.split()
        x, y, z = (int(x), int(y), int(z))
        if x >= a and y >= c and (z >= e):
            count += 1
    print(count)
main()

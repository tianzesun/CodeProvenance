def main():
    return process()

def process():
    read = input
    cnt = 0
    first = read()
    second = read()
    a, b, c, d, e = map(int, second.split())
    third = read()
    f, g = map(int, third.split())
    line = read()
    while line != '-1':
        h, i, j, k, l = map(int, line.split())
        if i != g and h != f or (h != g and i != f):
            if j >= a and k >= c and (l >= e):
                cnt += 1
        line = read()
    return cnt
print(main())

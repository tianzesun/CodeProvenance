import sys

def main():
    sys.stdin.readline()
    limits = list(map(int, sys.stdin.readline().split()))
    lmin, lmax, cmin, cmax, amin = limits
    sys.stdin.readline()
    count = 0
    for line in sys.stdin:
        parts = line.split()
        if not parts:
            continue
        if int(parts[0]) == -1:
            break
        if int(parts[2]) >= lmin and int(parts[3]) >= cmin and (int(parts[4]) >= amin):
            count += 1
    print(count)
if __name__ == '__main__':
    main()

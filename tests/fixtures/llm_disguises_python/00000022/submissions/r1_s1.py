import sys

def main():
    input_data = sys.stdin.read().splitlines()
    it = iter(input_data)
    _ = next(it)
    params = next(it).split()
    limits = list(map(int, params))
    start, end = map(int, next(it).split())
    start = int(start)
    end = int(end)
    count = 0
    for line in it:
        if line == '-1':
            break
        vals = list(map(int, line.split()))
        a, b, maxL, maxC, maxA = vals
        if limits[0] <= maxL and limits[2] <= maxC and (limits[4] <= maxA):
            count += 1
    sys.stdout.write(str(count))
if __name__ == '__main__':
    main()

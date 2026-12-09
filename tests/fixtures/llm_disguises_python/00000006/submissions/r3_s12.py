import sys

def main():
    seq = []
    for line in sys.stdin:
        val = int(line.strip())
        if val == 0:
            break
        seq.append(val)
    eliminate(seq)
    for x in seq:
        if x is not None:
            print(x)

def eliminate(lst):
    n = len(lst)
    for i in range(n):
        if lst[i] is None:
            continue
        j = i + 1
        while j < n:
            if lst[j] == lst[i]:
                wipe(i + 1, j, lst)
                break
            j += 1

def wipe(start, end, lst):
    for k in range(start, end + 1):
        lst[k] = None
if __name__ == '__main__':
    main()

import sys

def process():
    numbers = []
    n = int(input())
    while n:
        numbers.append(n)
        n = int(input())
    unique = []
    for idx in range(len(numbers)):
        val = numbers[idx]
        if val not in unique:
            unique.append(val)
        else:
            cut = unique.index(val) + 1
            unique = unique[:cut] + unique[idx:]
    for item in unique:
        print(item)
process()

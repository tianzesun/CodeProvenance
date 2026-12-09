def exercicio():
    count = 0
    ways = []
    x = input()
    marge = input().split()
    zero = input()
    targets = input().split()
    while targets != ['-1']:
        if int(targets[2]) >= int(marge[0]) and int(targets[3]) >= int(marge[2]) and (int(targets[4]) >= int(marge[4])):
            count = count + 1
        targets = input().split()
    return count
print(exercicio())

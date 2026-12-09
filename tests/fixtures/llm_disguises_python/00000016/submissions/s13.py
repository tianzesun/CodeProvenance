def ex1():
    p1 = input()
    p2 = input()
    lp1 = len(p1)
    lp2 = len(p2)
    for i in range(min([lp1, lp2])):
        if p1[i] == p2[i]:
            continue
        else:
            result = str(p1[i]) + str(p2[i])
            print(result)
            return
    print('Nenhum')
    return
ex1()

def teste():
    n = input()
    nq = input().split()
    nt = input()
    n1 = input().split()
    soma = 0
    while n1[0] != '-1':
        if int(n1[2]) >= int(nq[0]):
            if int(n1[3]) >= int(nq[2]):
                if int(n1[4]) >= int(nq[4]):
                    soma = soma + 1
        n1 = input().split()
    print(soma)
teste()

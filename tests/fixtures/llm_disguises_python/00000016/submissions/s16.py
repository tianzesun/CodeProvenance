def a():
    linha1 = input()
    linha2 = input()
    flag = 0
    if len(linha1) >= len(linha2):
        maxi = len(linha2)
    else:
        maxi = len(linha1)
    for i in range(maxi):
        if linha1[i] != linha2[i]:
            res = linha1[i] + linha2[i]
            flag = 1
            break
    if flag == 0:
        print('Nenhum')
    else:
        print(res)
a()

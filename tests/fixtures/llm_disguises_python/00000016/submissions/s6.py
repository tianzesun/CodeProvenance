def sopa():
    flag = True
    palavraum = input()
    palavradois = input()
    i = 0
    for i in range(len(palavraum)):
        if flag == True:
            if palavraum[i] != palavradois[i]:
                print(palavraum[i] + palavradois[i])
                flag = False
    if flag == True:
        print('Nenhum')
sopa()

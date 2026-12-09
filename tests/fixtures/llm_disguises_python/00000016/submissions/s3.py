def programa():
    final = ''
    for i in range(2):
        x = input()
        y = input()
        for i in range(len(x)):
            if x[i] != y[i]:
                final = str(x[i]) + str(y[i])
                break
        if len(final) != 0:
            print(final)
        else:
            print('Nenhum')
        return
programa()
